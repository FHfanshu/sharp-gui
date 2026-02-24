import os
import subprocess
import json
import sys
import threading
import queue
import time
import uuid
import shutil
import tempfile
import base64
import gzip
import ipaddress
import numpy as np
from io import BytesIO
from flask import Flask, render_template, request, jsonify, send_from_directory, Response
from werkzeug.utils import secure_filename
from werkzeug.exceptions import RequestEntityTooLarge
from PIL import Image
from plyfile import PlyData

try:
    stdout_reconfigure = getattr(sys.stdout, 'reconfigure', None)
    stderr_reconfigure = getattr(sys.stderr, 'reconfigure', None)
    if callable(stdout_reconfigure):
        stdout_reconfigure(encoding='utf-8', errors='replace')
    if callable(stderr_reconfigure):
        stderr_reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

# --- 配置 ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, 'config.json')
app = Flask(__name__, template_folder=os.path.join(BASE_DIR, 'templates'))

GYRO_STATE_LOCK = threading.Lock()
GYRO_STATE = {
    'alpha': 0.0,
    'beta': 0.0,
    'gamma': 0.0,
    'timestamp_ms': 0,
    'source': '',
}

# 模型文件路径 (可选本地缓存)
MODEL_DIR = os.path.join(BASE_DIR, 'models')
DEFAULT_MODEL_FILENAME = 'sharp_2572gikvuh.pt'
DEFAULT_MODEL_PATH = os.path.join(MODEL_DIR, DEFAULT_MODEL_FILENAME)

# 默认文件夹
DEFAULT_WORKSPACE_FOLDER = BASE_DIR  # 工作目录默认为应用根目录


def load_config():
    """加载配置文件"""
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r') as f:
                config = json.load(f)
                # 兼容旧配置格式
                if 'workspace_folder' not in config and 'input_folder' in config:
                    # 从旧格式迁移：取 input_folder 的父目录作为 workspace
                    old_input = config.get('input_folder', '')
                    if old_input.endswith('/inputs') or old_input.endswith('\\inputs'):
                        config['workspace_folder'] = os.path.dirname(old_input)
                    else:
                        config['workspace_folder'] = DEFAULT_WORKSPACE_FOLDER
                return config
        except:
            pass
    return {'workspace_folder': DEFAULT_WORKSPACE_FOLDER}


def save_config(config):
    """保存配置文件"""
    with open(CONFIG_FILE, 'w') as f:
        json.dump(config, f, indent=2)


def is_local_request():
    """检测是否为本机或受信任局域网访问。"""
    remote_addr = (request.remote_addr or '').strip()
    if not remote_addr:
        return False

    allow_lan_control = os.environ.get('SHARP_ALLOW_LAN_CONTROL', '1').strip() != '0'
    try:
        ip = ipaddress.ip_address(remote_addr.split('%')[0])
        if ip.is_loopback:
            return True
        if allow_lan_control and (ip.is_private or ip.is_link_local):
            return True
        return False
    except ValueError:
        return remote_addr == 'localhost'


# 加载配置
config = load_config()
WORKSPACE_FOLDER = config.get('workspace_folder', DEFAULT_WORKSPACE_FOLDER)
INPUT_FOLDER = os.path.join(WORKSPACE_FOLDER, 'inputs')
OUTPUT_FOLDER = os.path.join(WORKSPACE_FOLDER, 'outputs')
THUMBNAIL_FOLDER = os.path.join(INPUT_FOLDER, '.thumbnails')

# 确保文件夹存在
os.makedirs(INPUT_FOLDER, exist_ok=True)
os.makedirs(OUTPUT_FOLDER, exist_ok=True)
os.makedirs(THUMBNAIL_FOLDER, exist_ok=True)

app.config['WORKSPACE_FOLDER'] = WORKSPACE_FOLDER
app.config['INPUT_FOLDER'] = INPUT_FOLDER
app.config['OUTPUT_FOLDER'] = OUTPUT_FOLDER
app.config['THUMBNAIL_FOLDER'] = THUMBNAIL_FOLDER

# 默认禁止 CPU 推理，避免内存打爆导致系统卡死。
# 如确实需要 CPU 回退，可在启动前设置 SHARP_DISABLE_CPU=0。
DISABLE_CPU_INFERENCE = os.environ.get('SHARP_DISABLE_CPU', '1').strip() != '0'
VALID_PRECISIONS = {'auto', 'fp32', 'fp16', 'bf16'}
ACCESS_VIOLATION_CODES = (3221225477, -1073741819)
OOM_PATTERNS = (
    'defaultcpuallocator: not enough memory',
    'out of memory',
    'bad allocation',
    'std::bad_alloc',
    'cuda out of memory',
)


def _parse_int_env(name: str, default: int, min_value: int, max_value: int) -> int:
    value = os.environ.get(name, '').strip()
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError:
        print(f"⚠️ Invalid {name}={value}, fallback to {default}")
        return default
    return max(min_value, min(max_value, parsed))


DEFAULT_CUDA_INTERNAL_SIZE = _parse_int_env(
    'SHARP_CUDA_INTERNAL_SIZE',
    default=768,
    min_value=512,
    max_value=1536,
)
MAX_INFERENCE_LONG_EDGE = _parse_int_env(
    'SHARP_MAX_INFERENCE_PX',
    default=2048,
    min_value=512,
    max_value=4096,
)
MAX_PROCESS_RSS_MB = _parse_int_env(
    'SHARP_MAX_PROCESS_MB',
    default=6144,
    min_value=1024,
    max_value=32768,
)
MAX_UPLOAD_MB = _parse_int_env(
    'SHARP_MAX_UPLOAD_MB',
    default=64,
    min_value=8,
    max_value=512,
)
app.config['MAX_CONTENT_LENGTH'] = MAX_UPLOAD_MB * 1024 * 1024
DEFAULT_CUDA_PRECISION = os.environ.get('SHARP_CUDA_PRECISION', 'fp16').strip().lower()
if DEFAULT_CUDA_PRECISION not in VALID_PRECISIONS:
    print(f"⚠️ Invalid SHARP_CUDA_PRECISION={DEFAULT_CUDA_PRECISION}, fallback to fp16")
    DEFAULT_CUDA_PRECISION = 'fp16'


def _nvidia_smi_ok(timeout: float = 3.0) -> bool:
    """用 nvidia-smi 快速探测 GPU 是否可用，避免 CUDA 异常时阻塞。"""
    nvidia_smi = shutil.which('nvidia-smi')
    if not nvidia_smi:
        return False
    try:
        out = subprocess.check_output(
            [nvidia_smi, '--query-gpu=name', '--format=csv,noheader'],
            text=True, stderr=subprocess.DEVNULL, timeout=timeout,
        )
        return bool(out.strip())
    except Exception:
        return False


def choose_sharp_device():
    """选择 sharp 推理设备，可通过 SHARP_DEVICE 强制覆盖。"""
    forced = os.environ.get('SHARP_DEVICE', '').strip().lower()
    if forced in ('cpu', 'cuda', 'mps', 'default'):
        return forced

    # 优先用 nvidia-smi 探测，避免 OOM 后 torch.cuda 调用阻塞
    if _nvidia_smi_ok():
        try:
            import torch
            if torch.cuda.is_available():
                return 'cuda'
        except Exception:
            return 'cuda'  # torch 未安装，让子进程报错

    try:
        import torch
        if hasattr(torch, 'mps') and torch.mps.is_available():
            return 'mps'
        # nvidia-smi 不可用但 torch 能检测到 CUDA（如容器环境）
        if torch.cuda.is_available():
            return 'cuda'
        return 'cpu'
    except Exception:
        return 'default'


def is_cpu_like_device(device: str) -> bool:
    """判断是否是 CPU 回退路径。"""
    return device in ('cpu', 'default')


def choose_sharp_precision(device: str) -> str:
    """选择推理精度，可通过 SHARP_PRECISION 覆盖。"""
    forced = os.environ.get('SHARP_PRECISION', '').strip().lower()
    if forced in VALID_PRECISIONS:
        return forced

    if device == 'cuda':
        return DEFAULT_CUDA_PRECISION
    return 'fp32'


def make_friendly_error(raw_error: str, return_code=None) -> str:
    """将常见报错转成更容易理解的提示。"""
    text = (raw_error or '').lower()

    if return_code in ACCESS_VIOLATION_CODES:
        return (
            'Sharp crashed with Windows access violation (0xC0000005). '
            'This is usually GPU memory/driver instability. '
            'Try closing GPU-heavy apps, updating GPU driver, and reduce '
            'SHARP_CUDA_INTERNAL_SIZE to 1024 (or 768) before starting the server.'
        )

    if any(p in text for p in OOM_PATTERNS):
        return (
            'Out of memory during inference. '
            'Try enabling CUDA (install GPU PyTorch), close memory-heavy apps, '
            'or reduce SHARP_INTERNAL_SIZE (or SHARP_CUDA_INTERNAL_SIZE) before starting the server.'
        )

    if 'torch not compiled with cuda enabled' in text:
        return (
            'CUDA is requested but current PyTorch build is CPU-only. '
            'Install CUDA-enabled torch/torchvision in the venv and retry.'
        )

    return raw_error if raw_error else 'Unknown error'


def is_probable_memory_failure(raw_error: str, return_code=None) -> bool:
    """判断是否可能由显存/内存不足导致，可用于自动降级重试。"""
    text = (raw_error or '').lower()
    if return_code in ACCESS_VIOLATION_CODES:
        return True
    return any(pattern in text for pattern in OOM_PATTERNS)


def _monitor_process_memory(pid, max_rss_mb, stop_event):
    """后台监控子进程内存，超限则杀掉，防止拖垮系统。

    使用 psutil（如果可用）或 Windows tasklist 回退。
    """
    try:
        import psutil
        proc = psutil.Process(pid)
        while not stop_event.is_set():
            try:
                mem_mb = proc.memory_info().rss / (1024 * 1024)
                if mem_mb > max_rss_mb:
                    print(f"🛑 子进程 PID={pid} 内存 {mem_mb:.0f}MB 超过限制 {max_rss_mb}MB，强制终止")
                    proc.kill()
                    return
            except psutil.NoSuchProcess:
                return
            stop_event.wait(2)
        return
    except ImportError:
        pass

    # psutil 不可用，Windows 下用 tasklist 回退
    if sys.platform == 'win32':
        while not stop_event.is_set():
            try:
                out = subprocess.check_output(
                    ['tasklist', '/FI', f'PID eq {pid}', '/FO', 'CSV', '/NH'],
                    text=True, stderr=subprocess.DEVNULL, timeout=5,
                )
                # 格式: "python.exe","1234","Console","1","123,456 K"
                for line in out.strip().splitlines():
                    parts = line.split('"')
                    if len(parts) >= 10:
                        mem_str = parts[9].replace(',', '').replace(' K', '').strip()
                        try:
                            mem_mb = int(mem_str) / 1024
                            if mem_mb > max_rss_mb:
                                print(f"🛑 子进程 PID={pid} 内存 {mem_mb:.0f}MB 超过限制 {max_rss_mb}MB，强制终止")
                                subprocess.run(['taskkill', '/F', '/PID', str(pid)],
                                               capture_output=True, timeout=5)
                                return
                        except ValueError:
                            pass
            except Exception:
                pass
            stop_event.wait(3)


def _get_free_vram_mb():
    """检测当前可用 CUDA 显存 (MB)，不可用则返回 None。"""
    # 优先使用 nvidia-smi，避免在 CUDA 状态异常时卡在 torch.cuda 调用
    nvidia_smi = shutil.which('nvidia-smi')

    if nvidia_smi:
        try:
            out = subprocess.check_output(
                [nvidia_smi, '--query-gpu=memory.free', '--format=csv,noheader,nounits'],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
            values = []
            for line in out.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    values.append(float(line))
                except ValueError:
                    continue
            if values:
                return min(values)
        except Exception:
            pass

    # 仅在显式开启时才回退 torch 探测，避免显卡异常时阻塞
    if os.environ.get('SHARP_VRAM_PROBE_TORCH', '0').strip() != '1':
        return None

    try:
        import torch
        if torch.cuda.is_available():
            free, _total = torch.cuda.mem_get_info()
            return free / (1024 * 1024)
    except Exception:
        pass
    return None


def _auto_tune_internal_size(device, current_size):
    """根据可用显存主动调整 INTERNAL_SIZE，避免 OOM。

    返回 (adjusted_size, reason_or_None)。
    """
    if device != 'cuda':
        return current_size, None

    free_mb = _get_free_vram_mb()
    if free_mb is None:
        return current_size, None

    # 经验阈值：INTERNAL_SIZE 768 大约需要 ~2.5GB 显存
    # 每降 256 约省 ~800MB
    if free_mb < 1500 and current_size > 512:
        new_size = 512
        reason = f"可用显存仅 {free_mb:.0f}MB，主动降至 INTERNAL_SIZE={new_size}"
        return new_size, reason
    if free_mb < 2500 and current_size > 768:
        new_size = 768
        reason = f"可用显存 {free_mb:.0f}MB 偏低，降至 INTERNAL_SIZE={new_size}"
        return new_size, reason

    return current_size, None


def generate_thumbnail(input_path, filename):
    """生成缩略图 (200px 宽度, JPEG 80% 质量)"""
    try:
        thumb_path = os.path.join(THUMBNAIL_FOLDER, os.path.splitext(filename)[0] + '.jpg')
        with Image.open(input_path) as img:
            # 转换为 RGB (处理 PNG 透明度)
            if img.mode in ('RGBA', 'P'):
                img = img.convert('RGB')
            # 计算缩放比例
            width = 200
            ratio = width / img.width
            height = int(img.height * ratio)
            # 生成缩略图
            img_resized = img.resize((width, height), Image.LANCZOS)
            img_resized.save(thumb_path, 'JPEG', quality=80)
        return thumb_path
    except Exception as e:
        print(f"⚠️ Thumbnail generation failed for {filename}: {e}")
        return None


def clamp_image_for_inference(input_path, max_long_edge=None):
    """推理前检查图片尺寸，过大则缩放，防止显存爆炸。

    返回实际用于推理的路径（可能是原路径，也可能是缩放后的临时路径）。
    """
    if max_long_edge is None:
        max_long_edge = MAX_INFERENCE_LONG_EDGE
    try:
        with Image.open(input_path) as img:
            long_edge = max(img.width, img.height)
            if long_edge <= max_long_edge:
                return input_path, False
            ratio = max_long_edge / long_edge
            new_w = int(img.width * ratio)
            new_h = int(img.height * ratio)
            if img.mode in ('RGBA', 'P'):
                img = img.convert('RGB')
            resized = img.resize((new_w, new_h), Image.LANCZOS)
            # 保存到临时目录，保持原文件名（sharp 用文件名作为输出基名）
            tmp_dir = tempfile.mkdtemp(prefix='sharp-clamp-')
            original_name = os.path.basename(input_path)
            clamped_path = os.path.join(tmp_dir, original_name)
            resized.save(clamped_path, quality=95)
            print(f"📐 图片过大 ({img.width}x{img.height})，已缩放至 {new_w}x{new_h}")
            return clamped_path, True
    except Exception as e:
        print(f"⚠️ clamp_image_for_inference failed: {e}")
        return input_path, False


def ply_to_splat(ply_path):
    """将 PLY 文件转换为更紧凑的 .splat 格式 (向量化版本)

    PLY 格式: 每点 56 bytes (14 × float32)
    Splat 格式: 每点 32 bytes (position: 12, scales: 12, color: 4, rot: 4)
    压缩比: ~43% 节省
    """
    plydata = PlyData.read(ply_path)
    vert = plydata["vertex"]
    n = len(vert)

    # 按重要性排序 (大且不透明的点优先)
    sorted_indices = np.argsort(
        -np.exp(vert["scale_0"] + vert["scale_1"] + vert["scale_2"])
        / (1 + np.exp(-vert["opacity"]))
    )

    SH_C0 = 0.28209479177387814  # 球谐函数 0 阶系数
    buf = np.empty((n, 32), dtype=np.uint8)

    # Position: 3 × float32 = 12 bytes
    pos = np.column_stack([vert["x"], vert["y"], vert["z"]]).astype(np.float32)
    buf[:, 0:12] = pos[sorted_indices].view(np.uint8).reshape(n, 12)

    # Scales: 3 × float32 = 12 bytes
    scales = np.exp(
        np.column_stack([vert["scale_0"], vert["scale_1"], vert["scale_2"]]).astype(np.float32)
    )
    buf[:, 12:24] = scales[sorted_indices].view(np.uint8).reshape(n, 12)

    # Color + Opacity: 4 × uint8 = 4 bytes
    color = np.column_stack([
        0.5 + SH_C0 * vert["f_dc_0"],
        0.5 + SH_C0 * vert["f_dc_1"],
        0.5 + SH_C0 * vert["f_dc_2"],
        1.0 / (1.0 + np.exp(-vert["opacity"].astype(np.float64))),
    ])
    buf[:, 24:28] = (color[sorted_indices] * 255).clip(0, 255).astype(np.uint8)

    # Rotation quaternion: 4 × uint8 = 4 bytes (normalized)
    rot = np.column_stack([
        vert["rot_0"], vert["rot_1"], vert["rot_2"], vert["rot_3"]
    ]).astype(np.float32)
    norms = np.linalg.norm(rot, axis=1, keepdims=True)
    norms[norms == 0] = 1.0  # 避免除零
    rot_normalized = (rot / norms) * 128 + 128
    buf[:, 28:32] = rot_normalized[sorted_indices].clip(0, 255).astype(np.uint8)

    return buf.tobytes()

# --- 后台任务队列系统 (线程安全版) ---
task_queue = queue.Queue()
task_status = {}
task_lock = threading.Lock()  # 线程锁保护 task_status
running_processes = {}  # 存储运行中的进程，用于取消任务

# 任务清理配置
TASK_RETENTION_SECONDS = 3600  # 已完成任务保留1小时
CLEANUP_INTERVAL = 300  # 每5分钟清理一次


def cleanup_old_tasks():
    """定期清理已完成的旧任务，防止内存泄漏"""
    while True:
        time.sleep(CLEANUP_INTERVAL)
        cutoff = time.time() - TASK_RETENTION_SECONDS
        with task_lock:
            old_ids = [
                k for k, v in task_status.items()
                if v['created_at'] < cutoff and v['status'] in ('completed', 'failed')
            ]
            for task_id in old_ids:
                del task_status[task_id]
            if old_ids:
                print(f"🧹 Cleaned up {len(old_ids)} old tasks")


def worker():
    """后台工作线程，持续处理队列中的任务"""
    print("👷 Worker thread started...")
    while True:
        task_id = task_queue.get()
        if task_id is None:
            break
        
        with task_lock:
            task = task_status.get(task_id)
            if not task or task['status'] == 'cancelled':
                # 任务被取消或不存在，跳过
                task_queue.task_done()
                continue
            input_path = task['input_path']
            output_folder = task['output_folder']
            filename = task['filename']
        
        print(f"🔄 Processing task {task_id}: {filename}")
        with task_lock:
            task_status[task_id]['status'] = 'processing'
            task_status[task_id]['progress'] = 0
            task_status[task_id]['stage'] = 'starting'
        
        # 构建命令
        device = choose_sharp_device()
        precision = choose_sharp_precision(device)
        if DISABLE_CPU_INFERENCE and is_cpu_like_device(device):
            error_msg = (
                "CPU inference is disabled to prevent OOM/system freeze. "
                "CUDA is not available in current environment. "
                "Please install CUDA-enabled PyTorch in venv, then retry."
            )
            with task_lock:
                if task_status.get(task_id, {}).get('status') != 'cancelled':
                    task_status[task_id]['status'] = 'failed'
                    task_status[task_id]['error'] = error_msg
            print(f"⛔ Task {task_id} blocked: {error_msg}")
            task_queue.task_done()
            continue

        # 推理前检查图片尺寸，过大则缩放
        inference_path, was_clamped = clamp_image_for_inference(input_path)

        cmd = [
            "sharp", "predict",
            "-i", inference_path,
            "-o", output_folder,
            "--device", device,
            "--precision", precision,
        ]

        if os.path.exists(DEFAULT_MODEL_PATH):
            cmd.extend(["-c", DEFAULT_MODEL_PATH])
            print(f"📦 Using local model: {DEFAULT_MODEL_PATH}")
        else:
            print(f"⚠️ Local model not found, will download: {DEFAULT_MODEL_PATH}")

        process_env = os.environ.copy()
        if device == 'cuda' and not process_env.get('SHARP_INTERNAL_SIZE'):
            process_env['SHARP_INTERNAL_SIZE'] = str(DEFAULT_CUDA_INTERNAL_SIZE)
            print(
                f"⚙️ CUDA memory profile enabled: SHARP_INTERNAL_SIZE={process_env['SHARP_INTERNAL_SIZE']}"
            )
        if not DISABLE_CPU_INFERENCE and device == 'cpu' and not process_env.get('SHARP_INTERNAL_SIZE'):
            process_env['SHARP_INTERNAL_SIZE'] = '768'
            print("⚙️ CPU mode detected, set SHARP_INTERNAL_SIZE=768 to reduce memory usage")

        # 根据可用显存主动降级
        current_size = int(process_env.get('SHARP_INTERNAL_SIZE', DEFAULT_CUDA_INTERNAL_SIZE))
        tuned_size, tune_reason = _auto_tune_internal_size(device, current_size)
        if tune_reason:
            process_env['SHARP_INTERNAL_SIZE'] = str(tuned_size)
            print(f"⚠️ {tune_reason}")

        print(f"🧠 Inference device: {device}, precision: {precision}")
        
        def parse_internal_size(active_env):
            raw = (active_env.get('SHARP_INTERNAL_SIZE') or '').strip()
            if not raw:
                return DEFAULT_CUDA_INTERNAL_SIZE
            try:
                return int(raw)
            except ValueError:
                return DEFAULT_CUDA_INTERNAL_SIZE

        def run_sharp_once(active_env):
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=active_env,
                creationflags=(subprocess.BELOW_NORMAL_PRIORITY_CLASS if sys.platform == 'win32' else 0),
            )

            # 启动内存监控线程
            mem_stop = threading.Event()
            mem_thread = threading.Thread(
                target=_monitor_process_memory,
                args=(process.pid, MAX_PROCESS_RSS_MB, mem_stop),
                daemon=True,
            )
            mem_thread.start()

            with task_lock:
                running_processes[task_id] = process

            output_lines = []
            cancelled = False
            for line in iter(process.stdout.readline, ''):
                if not line:
                    break

                with task_lock:
                    if task_status.get(task_id, {}).get('status') == 'cancelled':
                        cancelled = True
                        break

                output_lines.append(line)
                line_lower = line.lower()

                with task_lock:
                    if 'downloading' in line_lower or 'download' in line_lower:
                        task_status[task_id]['progress'] = 5
                        task_status[task_id]['stage'] = 'downloading'
                    elif 'loading checkpoint' in line_lower:
                        task_status[task_id]['progress'] = 10
                        task_status[task_id]['stage'] = 'loading'
                    elif 'processing' in line_lower and filename.split('.')[0].lower() in line_lower:
                        task_status[task_id]['progress'] = 15
                        task_status[task_id]['stage'] = 'processing'
                    elif 'preprocessing' in line_lower:
                        task_status[task_id]['progress'] = 25
                        task_status[task_id]['stage'] = 'preprocessing'
                    elif 'inference' in line_lower:
                        task_status[task_id]['progress'] = 50
                        task_status[task_id]['stage'] = 'inference'
                    elif 'postprocessing' in line_lower:
                        task_status[task_id]['progress'] = 80
                        task_status[task_id]['stage'] = 'postprocessing'
                    elif 'saving' in line_lower:
                        task_status[task_id]['progress'] = 95
                        task_status[task_id]['stage'] = 'saving'

            if cancelled:
                mem_stop.set()
                process.terminate()
                try:
                    process.wait(timeout=5)
                except Exception:
                    process.kill()
                return None, output_lines, True

            mem_stop.set()
            process.stdout.close()
            return process.wait(), output_lines, False

        try:
            return_code, output_lines, cancelled = run_sharp_once(process_env)
            if cancelled:
                print(f"🛑 Task {task_id} cancelled by user.")
                task_queue.task_done()
                continue

            stderr_output = ''.join(output_lines)
            retry_attempt = 0
            cancelled_during_retry = False
            downscale_applied = False
            while return_code != 0 and is_probable_memory_failure(stderr_output, return_code):
                current_size = parse_internal_size(process_env)
                retry_size = max(512, current_size - 256)

                if retry_size < current_size:
                    # 阶段1: 降 INTERNAL_SIZE
                    retry_attempt += 1
                    print(
                        f"⚠️ CUDA memory instability detected (attempt {retry_attempt}), "
                        f"retrying with SHARP_INTERNAL_SIZE={retry_size}"
                    )
                    process_env['SHARP_INTERNAL_SIZE'] = str(retry_size)
                elif not downscale_applied:
                    # 阶段2: INTERNAL_SIZE 已到底，缩小图片再试
                    retry_attempt += 1
                    smaller_edge = int(MAX_INFERENCE_LONG_EDGE * 0.6)
                    print(
                        f"⚠️ INTERNAL_SIZE 已最低，尝试缩小图片至 {smaller_edge}px (attempt {retry_attempt})"
                    )
                    new_path, did_clamp = clamp_image_for_inference(
                        input_path, max_long_edge=smaller_edge
                    )
                    if did_clamp:
                        # 清理之前的 clamped 临时目录
                        if was_clamped and inference_path != input_path:
                            try:
                                shutil.rmtree(os.path.dirname(inference_path), ignore_errors=True)
                            except Exception:
                                pass
                        inference_path = new_path
                        was_clamped = True
                        cmd[cmd.index('-i') + 1] = inference_path
                        downscale_applied = True
                        # 重置 INTERNAL_SIZE 回默认值再试
                        process_env['SHARP_INTERNAL_SIZE'] = str(DEFAULT_CUDA_INTERNAL_SIZE)
                    else:
                        break  # 缩放失败，放弃
                else:
                    break  # 所有降级手段用尽

                with task_lock:
                    if task_status.get(task_id, {}).get('status') != 'cancelled':
                        task_status[task_id]['stage'] = 'retrying'
                        task_status[task_id]['progress'] = max(
                            task_status[task_id].get('progress', 0), 12
                        )

                return_code, retry_lines, cancelled = run_sharp_once(process_env)
                if cancelled:
                    cancelled_during_retry = True
                    break
                output_lines.extend(retry_lines)
                stderr_output = ''.join(output_lines)

            if cancelled_during_retry:
                print(f"🛑 Task {task_id} cancelled by user.")
                task_queue.task_done()
                continue

            if return_code == 0:
                # 检查输出文件是否存在
                name_without_ext = os.path.splitext(filename)[0]
                expected_ply = os.path.join(output_folder, name_without_ext + ".ply")
                
                with task_lock:
                    if os.path.exists(expected_ply):
                        task_status[task_id]['status'] = 'completed'
                        task_status[task_id]['progress'] = 100
                        task_status[task_id]['stage'] = 'done'
                        print(f"✅ Task {task_id} completed successfully.")
                    else:
                        task_status[task_id]['status'] = 'failed'
                        task_status[task_id]['error'] = 'Output file not found after execution.'
                        print(f"❌ Task {task_id} failed: Output missing.")
            else:
                friendly_error = make_friendly_error(stderr_output, return_code)
                with task_lock:
                    # 检查是否是因为取消而失败
                    if task_status.get(task_id, {}).get('status') != 'cancelled':
                        task_status[task_id]['status'] = 'failed'
                        task_status[task_id]['error'] = friendly_error
                if stderr_output:
                    print("❌ Sharp stderr:")
                    print(stderr_output)
                if friendly_error and friendly_error != stderr_output:
                    print("💡 Friendly error:")
                    print(friendly_error)
                print(f"❌ Task {task_id} failed with return code {return_code}")

        except Exception as e:
            with task_lock:
                if task_status.get(task_id, {}).get('status') != 'cancelled':
                    task_status[task_id]['status'] = 'failed'
                    task_status[task_id]['error'] = str(e)
            print(f"❌ Task {task_id} exception: {e}")
        finally:
            # 清理缩放临时文件及其临时目录
            if was_clamped and inference_path != input_path:
                try:
                    tmp_dir = os.path.dirname(inference_path)
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                except Exception:
                    pass
            # 清理进程引用
            with task_lock:
                running_processes.pop(task_id, None)
        
        task_queue.task_done()


# 启动后台线程
threading.Thread(target=worker, daemon=True).start()
# 启动清理线程
threading.Thread(target=cleanup_old_tasks, daemon=True).start()


# --- 路由 ---

@app.after_request
def after_request(response):
    response.headers.add('Access-Control-Allow-Origin', '*')
    response.headers.add('Access-Control-Allow-Headers', 'Content-Type,Authorization')
    response.headers.add('Access-Control-Allow-Methods', 'GET,PUT,POST,DELETE,OPTIONS')
    return response


@app.errorhandler(RequestEntityTooLarge)
def handle_request_entity_too_large(_error):
    return jsonify({
        'error': f'Upload too large. Max request size is {MAX_UPLOAD_MB} MB.'
    }), 413


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/gyro-relay')
def gyro_relay():
    return render_template('gyro_relay.html')


@app.route('/api/gyro-stream', methods=['GET', 'POST'])
def gyro_stream():
    """移动端上传陀螺仪数据，桌面端拉取最新数据。"""
    if not is_local_request():
        return jsonify({'error': 'Only available from trusted local network'}), 403

    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        try:
            alpha = float(data.get('alpha', 0.0))
            beta = float(data.get('beta', 0.0))
            gamma = float(data.get('gamma', 0.0))
        except (TypeError, ValueError):
            return jsonify({'error': 'Invalid gyro payload'}), 400

        source = secure_filename(str(data.get('source', '')).strip())
        timestamp_ms = int(time.time() * 1000)

        with GYRO_STATE_LOCK:
            GYRO_STATE['alpha'] = alpha
            GYRO_STATE['beta'] = beta
            GYRO_STATE['gamma'] = gamma
            GYRO_STATE['timestamp_ms'] = timestamp_ms
            GYRO_STATE['source'] = source

        return jsonify({'success': True, 'timestamp_ms': timestamp_ms})

    with GYRO_STATE_LOCK:
        payload = {
            'alpha': GYRO_STATE['alpha'],
            'beta': GYRO_STATE['beta'],
            'gamma': GYRO_STATE['gamma'],
            'timestamp_ms': GYRO_STATE['timestamp_ms'],
            'source': GYRO_STATE['source'],
        }

    max_age_ms = _parse_int_env('SHARP_GYRO_MAX_AGE_MS', default=1600, min_value=300, max_value=10000)
    age_ms = max(0, int(time.time() * 1000) - int(payload['timestamp_ms'] or 0))
    payload['is_fresh'] = bool(payload['timestamp_ms']) and age_ms <= max_age_ms
    payload['age_ms'] = age_ms
    return jsonify(payload)


@app.route('/api/gallery')
def get_gallery():
    """获取图库列表"""
    items = []
    if os.path.exists(OUTPUT_FOLDER):
        files = [f for f in os.listdir(OUTPUT_FOLDER) if f.endswith('.ply')]
        files.sort(key=lambda x: os.path.getmtime(os.path.join(OUTPUT_FOLDER, x)), reverse=True)

        for ply_filename in files:
            name_without_ext = os.path.splitext(ply_filename)[0]
            ply_path = os.path.join(OUTPUT_FOLDER, ply_filename)
            ply_rel_path = os.path.relpath(ply_path, BASE_DIR)
            
            # 获取文件大小
            ply_size = os.path.getsize(ply_path)
            
            img_rel_path = None
            thumb_rel_path = None
            for ext in ['.jpg', '.jpeg', '.png', '.webp', '.JPG', '.PNG']:
                possible_img = os.path.join(INPUT_FOLDER, name_without_ext + ext)
                if os.path.exists(possible_img):
                    img_rel_path = os.path.relpath(possible_img, BASE_DIR)
                    # 检查缩略图是否存在
                    thumb_path = os.path.join(THUMBNAIL_FOLDER, name_without_ext + '.jpg')
                    if os.path.exists(thumb_path):
                        thumb_rel_path = os.path.relpath(thumb_path, BASE_DIR)
                    break
            
            items.append({
                'id': name_without_ext,
                'name': name_without_ext,
                'model_url': f'/files/{ply_rel_path}',
                'image_url': f'/files/{img_rel_path}' if img_rel_path else None,
                'thumb_url': f'/files/{thumb_rel_path}' if thumb_rel_path else (f'/files/{img_rel_path}' if img_rel_path else None),
                'size': ply_size
            })
    return jsonify(items)


@app.route('/api/generate', methods=['POST'])
def generate():
    """批量接收文件并加入队列"""
    if 'file' not in request.files:
        return jsonify({'error': 'No file part'}), 400
    
    files = request.files.getlist('file')
    if not files or files[0].filename == '':
        return jsonify({'error': 'No selected file'}), 400

    created_tasks = []

    for file in files:
        if file:
            filename = secure_filename(file.filename)
            if not filename:
                continue
            input_path = os.path.join(app.config['INPUT_FOLDER'], filename)
            file.save(input_path)
            
            # 生成缩略图
            generate_thumbnail(input_path, filename)
            
            task_id = str(uuid.uuid4())
            task_info = {
                'id': task_id,
                'status': 'pending',
                'filename': filename,
                'input_path': input_path,
                'output_folder': app.config['OUTPUT_FOLDER'],
                'created_at': time.time(),
                'error': None
            }
            
            with task_lock:
                task_status[task_id] = task_info
            task_queue.put(task_id)
            created_tasks.append(task_info)
            print(f"📥 Task added: {filename} (ID: {task_id})")

    if not created_tasks:
        return jsonify({'error': 'No valid files found'}), 400

    return jsonify({
        'success': True,
        'message': f'{len(created_tasks)} tasks queued',
        'tasks': created_tasks
    })


@app.route('/api/tasks')
def get_tasks():
    """获取所有任务状态，支持智能轮询"""
    with task_lock:
        tasks = list(task_status.values())
    tasks.sort(key=lambda x: x['created_at'], reverse=True)
    
    # 计算是否有活跃任务，前端用于智能轮询
    has_active = any(t['status'] in ('pending', 'processing') for t in tasks)
    
    return jsonify({
        'tasks': tasks,
        'has_active': has_active  # 新增：告知前端是否需要频繁轮询
    })


@app.route('/api/task/<task_id>/cancel', methods=['POST'])
def cancel_task(task_id):
    """取消队列中的任务（包括运行中的任务）"""
    with task_lock:
        task = task_status.get(task_id)
        if not task:
            return jsonify({'success': False, 'error': 'Task not found'}), 404
        
        if task['status'] == 'pending':
            task['status'] = 'cancelled'
            return jsonify({'success': True, 'message': 'Task cancelled'})
        elif task['status'] == 'processing':
            # 标记为取消状态，worker 会检测到并终止进程
            task['status'] = 'cancelled'
            # 尝试立即终止进程
            process = running_processes.get(task_id)
            if process:
                try:
                    process.terminate()
                except:
                    pass
            return jsonify({'success': True, 'message': 'Task cancellation requested'})
        else:
            return jsonify({'success': False, 'error': f"Task already {task['status']}"}), 400



@app.route('/api/delete/<item_id>', methods=['DELETE'])
def delete_item(item_id):
    """删除图库项目 (包括原图和模型)"""
    try:
        # 删除模型
        ply_path = os.path.join(OUTPUT_FOLDER, item_id + ".ply")
        if os.path.exists(ply_path):
            os.remove(ply_path)
        
        # 删除原图 (尝试所有可能的扩展名)
        for ext in ['.jpg', '.jpeg', '.png', '.webp', '.JPG', '.PNG']:
            img_path = os.path.join(INPUT_FOLDER, item_id + ext)
            if os.path.exists(img_path):
                os.remove(img_path)
                
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/download/<item_id>')
def download_model(item_id):
    """下载模型文件"""
    ply_path = os.path.join(OUTPUT_FOLDER, item_id + ".ply")
    if not os.path.exists(ply_path):
        return jsonify({'error': 'File not found'}), 404
    
    return send_from_directory(
        OUTPUT_FOLDER, 
        item_id + ".ply",
        as_attachment=True,
        download_name=f"{item_id}.ply"
    )


@app.route('/files/<path:filename>')
def serve_files(filename):
    return send_from_directory(BASE_DIR, filename)


@app.route('/api/settings', methods=['GET', 'POST'])
def settings():
    """设置接口 - 仅本机/受信任局域网可访问"""
    is_local = is_local_request()
    
    if request.method == 'GET':
        # 返回当前设置和是否为本机访问
        return jsonify({
            'is_local': is_local,
            'workspace_folder': WORKSPACE_FOLDER if is_local else None,
            # 也返回实际路径供显示
            'input_folder': INPUT_FOLDER if is_local else None,
            'output_folder': OUTPUT_FOLDER if is_local else None
        })
    
    elif request.method == 'POST':
        if not is_local:
            return jsonify({'error': 'Settings can only be modified from trusted local network'}), 403
        
        data = request.get_json()
        new_config = load_config()
        
        if 'workspace_folder' in data:
            new_config['workspace_folder'] = data['workspace_folder']
            # 清除旧格式的配置
            new_config.pop('input_folder', None)
            new_config.pop('output_folder', None)
        
        save_config(new_config)
        
        return jsonify({
            'success': True,
            'message': 'Settings saved. Restart server to apply changes.'
        })


@app.route('/api/restart', methods=['POST'])
def restart_server():
    """重启服务器 - 仅本机/受信任局域网可访问"""
    if not is_local_request():
        return jsonify({'error': 'Restart can only be triggered from trusted local network'}), 403
    
    def do_restart():
        time.sleep(1)  # 等待响应发送完成
        print("🔄 Restarting server...")
        os.execv(sys.executable, [sys.executable] + sys.argv)
    
    # 在后台线程中执行重启，确保响应能先返回
    threading.Thread(target=do_restart, daemon=True).start()
    
    return jsonify({
        'success': True,
        'message': 'Server will restart in 1 second...'
    })


@app.route('/api/browse-folder', methods=['POST'])
def browse_folder():
    """调用系统原生文件夹选择对话框 (仅本机/受信任局域网可用)
    
    使用系统原生工具：
    - Linux: zenity (GTK) 或 kdialog (KDE)
    - macOS: osascript (AppleScript)
    - Windows: PowerShell
    """
    if not is_local_request():
        return jsonify({'error': 'Only available from trusted local network'}), 403
    
    import subprocess
    import platform
    
    data = request.get_json() or {}
    title = data.get('title', 'Select Folder')
    initial_dir = data.get('initial_dir', os.path.expanduser('~'))
    if not os.path.isdir(initial_dir):
        initial_dir = os.path.expanduser('~')
    
    system = platform.system()
    
    try:
        if system == 'Linux':
            # 优先使用 zenity (GTK，大多数 Linux 发行版都有)
            # 如果是 KDE，可以尝试 kdialog
            try:
                result = subprocess.run(
                    ['zenity', '--file-selection', '--directory', 
                     '--title=' + title, '--filename=' + initial_dir + '/'],
                    capture_output=True, text=True, timeout=120
                )
                if result.returncode == 0 and result.stdout.strip():
                    return jsonify({'success': True, 'path': result.stdout.strip()})
                elif result.returncode == 1:  # 用户取消
                    return jsonify({'success': False, 'cancelled': True})
            except FileNotFoundError:
                # zenity 不可用，尝试 kdialog
                try:
                    result = subprocess.run(
                        ['kdialog', '--getexistingdirectory', initial_dir, '--title', title],
                        capture_output=True, text=True, timeout=120
                    )
                    if result.returncode == 0 and result.stdout.strip():
                        return jsonify({'success': True, 'path': result.stdout.strip()})
                except FileNotFoundError:
                    pass
                    
        elif system == 'Darwin':  # macOS
            script = f'''
            tell application "System Events"
                activate
                set folderPath to choose folder with prompt "{title}" default location POSIX file "{initial_dir}"
                return POSIX path of folderPath
            end tell
            '''
            result = subprocess.run(
                ['osascript', '-e', script],
                capture_output=True, text=True, timeout=120
            )
            if result.returncode == 0 and result.stdout.strip():
                return jsonify({'success': True, 'path': result.stdout.strip().rstrip('/')})
            elif result.returncode != 0:
                return jsonify({'success': False, 'cancelled': True})
                
        elif system == 'Windows':
            # 使用 PowerShell 调用 Windows 文件夹选择器
            script = f'''
            Add-Type -AssemblyName System.Windows.Forms
            $browser = New-Object System.Windows.Forms.FolderBrowserDialog
            $browser.Description = "{title}"
            $browser.SelectedPath = "{initial_dir}"
            $browser.ShowNewFolderButton = $true
            if ($browser.ShowDialog() -eq "OK") {{
                Write-Output $browser.SelectedPath
            }}
            '''
            result = subprocess.run(
                ['powershell', '-Command', script],
                capture_output=True, text=True, timeout=120
            )
            if result.returncode == 0 and result.stdout.strip():
                return jsonify({'success': True, 'path': result.stdout.strip()})
        
        # 如果上面都失败了，返回错误
        return jsonify({
            'success': False, 
            'error': 'No dialog tool available. Please enter path manually.'
        }), 500
        
    except subprocess.TimeoutExpired:
        return jsonify({'success': False, 'cancelled': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500



@app.route('/api/export/<model_id>')
def export_model(model_id):
    """导出模型为独立 HTML 文件（完全离线，优化版）
    
    优化措施:
    1. PLY → .splat 格式 (每点 56 bytes → 32 bytes, 节省 43%)
    
    注意: 返回普通 HTML 文件 (浏览器可直接打开)
    如需进一步压缩，请使用外部 gzip 工具
    """
    # 查找 .ply 文件
    ply_filename = f"{model_id}.ply"
    ply_path = os.path.join(OUTPUT_FOLDER, ply_filename)
    
    if not os.path.exists(ply_path):
        return jsonify({'error': 'Model not found'}), 404
    
    try:
        print(f"📦 Exporting {model_id} with optimization...")
        
        # 转换 PLY → .splat 格式 (更紧凑)
        splat_data = ply_to_splat(ply_path)
        model_data = base64.b64encode(splat_data).decode('utf-8')
        
        ply_size = os.path.getsize(ply_path)
        splat_size = len(splat_data)
        print(f"   PLY: {ply_size / 1024 / 1024:.1f}MB → Splat: {splat_size / 1024 / 1024:.1f}MB ({100 - splat_size * 100 // ply_size}% smaller)")
        
        # 读取库文件并转 Base64 data URL
        lib_dir = os.path.join(BASE_DIR, 'static', 'lib')
        three_js_path = os.path.join(lib_dir, 'three.module.js')
        splats_js_path = os.path.join(lib_dir, 'gaussian-splats-3d.module.js')
        
        with open(three_js_path, 'rb') as f:
            three_js_b64 = base64.b64encode(f.read()).decode('utf-8')
        with open(splats_js_path, 'rb') as f:
            splats_js_b64 = base64.b64encode(f.read()).decode('utf-8')
        
        three_data_url = f"data:text/javascript;base64,{three_js_b64}"
        splats_data_url = f"data:text/javascript;base64,{splats_js_b64}"
        
        # 读取分享模板
        template_path = os.path.join(BASE_DIR, 'templates', 'share_template.html')
        with open(template_path, 'r', encoding='utf-8') as f:
            template = f.read()
        
        # 替换占位符
        html_content = template.replace('{{MODEL_DATA}}', model_data)
        html_content = html_content.replace('{{MODEL_NAME}}', model_id)
        html_content = html_content.replace('{{THREE_DATA_URL}}', three_data_url)
        html_content = html_content.replace('{{SPLATS_DATA_URL}}', splats_data_url)
        
        html_size = len(html_content.encode('utf-8'))
        print(f"   ✅ 导出完成: {ply_size / 1024 / 1024:.1f}MB → {html_size / 1024 / 1024:.1f}MB (原始 HTML 约 {100 * ply_size // html_size}% 大小)")
        
        # 返回 HTML 文件 (可直接在浏览器打开)
        response = Response(html_content, mimetype='text/html')
        response.headers['Content-Disposition'] = f'attachment; filename="{model_id}_share.html"'
        return response
        
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/transcode-record', methods=['POST'])
def transcode_record():
    """将前端录制的 WebM 转码为 MP4(H.265) / Animated WebP。"""
    def parse_int_form(name, default, minimum, maximum):
        raw = (request.form.get(name) or '').strip()
        if not raw:
            return default
        try:
            value = int(raw)
        except ValueError:
            return default
        return max(minimum, min(maximum, value))

    if 'video' not in request.files:
        return jsonify({'error': 'Missing video file'}), 400

    target_format = (request.form.get('target_format') or 'mp4').strip().lower()
    if target_format not in ('mp4', 'webp'):
        return jsonify({'error': 'Unsupported target format'}), 400

    if shutil.which('ffmpeg') is None:
        return jsonify({'error': 'ffmpeg not found in PATH'}), 500

    video_file = request.files['video']
    if not video_file or not video_file.filename:
        return jsonify({'error': 'Empty video upload'}), 400

    base_name = secure_filename((request.form.get('base_name') or 'spatial').strip()) or 'spatial'
    transcode_profile = (request.form.get('transcode_profile') or 'balanced').strip().lower()
    if transcode_profile not in ('speed', 'balanced', 'quality'):
        transcode_profile = 'balanced'

    mp4_bitrate_k = parse_int_form('mp4_bitrate_k', default=12000, minimum=2000, maximum=50000)
    record_fps = parse_int_form('record_fps', default=120, minimum=24, maximum=120)

    profile_presets = {
        'speed': {
            'mp4_preset': 'fast',
            'webp_quality': 60,
            'webp_compression': 4,
            'webp_fps': 12,
        },
        'balanced': {
            'mp4_preset': 'medium',
            'webp_quality': 70,
            'webp_compression': 5,
            'webp_fps': 15,
        },
        'quality': {
            'mp4_preset': 'slow',
            'webp_quality': 82,
            'webp_compression': 6,
            'webp_fps': 24,
        },
    }
    preset = profile_presets[transcode_profile]

    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            input_path = os.path.join(temp_dir, 'input.webm')
            output_path = os.path.join(temp_dir, f'output.{target_format}')
            video_file.save(input_path)

            if target_format == 'mp4':
                cmd = [
                    'ffmpeg', '-y',
                    '-i', input_path,
                    '-an',
                    '-r', str(record_fps),
                    '-vf', 'scale=trunc(iw/2)*2:trunc(ih/2)*2:flags=lanczos',
                    '-c:v', 'libx265',
                    '-preset', preset['mp4_preset'],
                    '-b:v', f'{mp4_bitrate_k}k',
                    '-maxrate', f'{mp4_bitrate_k}k',
                    '-bufsize', f'{mp4_bitrate_k * 2}k',
                    '-pix_fmt', 'yuv420p',
                    '-tag:v', 'hvc1',
                    '-movflags', '+faststart',
                    output_path,
                ]
            else:
                webp_fps = min(preset['webp_fps'], record_fps)
                cmd = [
                    'ffmpeg', '-y',
                    '-i', input_path,
                    '-an',
                    '-vf', f'fps={webp_fps},scale=iw:-1:flags=lanczos:force_original_aspect_ratio=decrease',
                    '-c:v', 'libwebp',
                    '-q:v', str(preset['webp_quality']),
                    '-compression_level', str(preset['webp_compression']),
                    '-loop', '0',
                    output_path,
                ]

            result = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
            if result.returncode != 0 or not os.path.exists(output_path):
                stderr = (result.stderr or '').strip()
                if len(stderr) > 1200:
                    stderr = stderr[-1200:]
                return jsonify({'error': f'ffmpeg transcode failed: {stderr or "unknown error"}'}), 500

            with open(output_path, 'rb') as f:
                output_data = f.read()

            mime_type = 'video/mp4' if target_format == 'mp4' else 'image/webp'
            response = Response(output_data, mimetype=mime_type)
            response.headers['Content-Disposition'] = (
                f'attachment; filename="{base_name}_spatial.{target_format}"'
            )
            return response
    except subprocess.TimeoutExpired:
        return jsonify({'error': 'ffmpeg transcode timeout'}), 504
    except Exception as e:
        return jsonify({'error': str(e)}), 500


if __name__ == '__main__':
    import socket
    
    # 获取本机局域网 IP (跨平台通用)
    def get_local_ip():
        """通过 hostname 解析获取所有本机 IP，返回第一个私有网络地址"""
        try:
            hostname = socket.gethostname()
            # 获取所有 IPv4 地址
            addrs = socket.getaddrinfo(hostname, None, socket.AF_INET)
            ips = list(set(ip[4][0] for ip in addrs))
            
            # 过滤：优先返回私有网络 IP
            for ip in ips:
                if ip.startswith('127.'):
                    continue
                # 排除 VPN/容器 常见网段
                if ip.startswith('28.0.') or ip.startswith('172.17.'):
                    continue
                # 私有网络地址: 192.168.x.x, 10.x.x.x, 172.16-31.x.x
                if ip.startswith('192.168.') or ip.startswith('10.'):
                    return ip
                if ip.startswith('172.'):
                    parts = ip.split('.')
                    if 16 <= int(parts[1]) <= 31:
                        return ip
            
            # 没有找到私有 IP，返回第一个非 127 的
            for ip in ips:
                if not ip.startswith('127.'):
                    return ip
        except:
            pass
        return '127.0.0.1'
    
    local_ip = os.environ.get('SHARP_LAN_IP') or get_local_ip()
    cert_file = os.path.join(BASE_DIR, 'cert.pem')
    key_file = os.path.join(BASE_DIR, 'key.pem')
    
    # 自定义启动日志，只显示正确的 IP 地址
    import logging
    log = logging.getLogger('werkzeug')
    log.setLevel(logging.WARNING)  # 抑制默认的 "Running on" 输出
    
    # 检查是否存在 SSL 证书
    if os.path.exists(cert_file) and os.path.exists(key_file):
        protocol = 'https'
        ssl_ctx = (cert_file, key_file)
    else:
        protocol = 'http'
        ssl_ctx = None
    
    # 输出简洁的启动信息（只在 reloader 子进程中输出，避免重复）
    if os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
        print(f' * Running on {protocol}://127.0.0.1:5050')
        print(f' * Running on {protocol}://{local_ip}:5050')
        print('Press CTRL+C to quit')
    
    if ssl_ctx:
        app.run(debug=True, port=5050, host='0.0.0.0', ssl_context=ssl_ctx)
    else:
        app.run(debug=True, port=5050, host='0.0.0.0')
