"""海康机器人 USB3 Vision 采集适配器。每台采集电脑的进程只打开一台指定相机。"""

from contextlib import ExitStack
import ctypes as ct
from functools import lru_cache
import math
import os
from pathlib import Path
import sys

from PIL import Image


def _paths(sdk_dir):
    """支持独立 SDK 目录和 MVS 安装程序设置的运行库、开发包路径。"""
    sdk_dir = sdk_dir or os.getenv("INSPECT_HIK_SDK")
    if sdk_dir:
        roots = [Path(sdk_dir).expanduser().resolve()]
    else:
        roots = []
        for key in ("MVCAM_SDK_PATH", "MVCAM_COMMON_RUNENV"):
            if os.getenv(key):
                path = Path(os.environ[key]).resolve()
                roots.extend((path, path.parent))
        for key in ("ProgramFiles", "ProgramFiles(x86)"):
            if os.getenv(key):
                roots.append(Path(os.environ[key]) / "MVS")
    runtime = bindings = None
    for root in roots:
        for path in (root / "runtime/Win64_x64", root / "Win64_x64", root):
            if runtime is None and (path / "MvCameraControl.dll").is_file():
                runtime = path
        for path in (root / "Development/Samples/Python/MvImport", root / "Samples/Python/MvImport"):
            if bindings is None and (path / "MvCameraControl_class.py").is_file():
                bindings = path
    if runtime is None or bindings is None:
        raise RuntimeError("未找到海康 MVS 运行库及 Python 开发包，请检查 SDK 目录或 INSPECT_HIK_SDK。")
    return runtime, bindings


@lru_cache(maxsize=1)
def _sdk(sdk_dir):
    """只在选用海康相机时加载 DLL。重连复用同一套 SDK，避免反复修改路径。"""
    if sys.platform != "win32" or ct.sizeof(ct.c_void_p) != 8:
        raise RuntimeError("此海康采集适配器需要 Windows 和 64 位 Python。")
    runtime, bindings = _paths(sdk_dir)
    os.environ["MVCAM_COMMON_RUNENV"] = str(runtime.parent)
    if str(runtime) not in os.environ["PATH"].split(os.pathsep):
        os.environ["PATH"] = str(runtime) + os.pathsep + os.environ["PATH"]
    sys.path.insert(0, str(bindings))
    try:
        # 官方包装模块内部按文件名加载 DLL，先用绝对路径加载对应版本。
        dll_dir = os.add_dll_directory(str(runtime))
        dll = ct.WinDLL(str(runtime / "MvCameraControl.dll"))
        import MvCameraControl_class as sdk
        return sdk, dll_dir, dll  # 保留目录句柄，后续枚举和取流仍需加载依赖。
    except (OSError, ImportError) as exc:
        raise RuntimeError("无法加载海康 SDK，请核对 64 位运行库和 Python 开发包。") from exc
    finally:
        sys.path.remove(str(bindings))


def _check(code, action):
    if code:
        raise RuntimeError(f"海康相机{action}（SDK 0x{code & 0xffffffff:08X}）")


def _text(field):
    return bytes(field).split(b"\0", 1)[0].decode("ascii", "replace").strip()


class HikCamera:
    """上下文内连续取图。关闭时先停止取流、恢复原曝光，再释放设备和 SDK。"""

    def __init__(self, model="MV-CS200-10UM", serial="", exposure_ms=14.0, sdk_dir=None):
        self.model, self.serial = model.strip(), serial.strip()
        if not self.model:
            raise ValueError("请指定海康相机型号。")
        if exposure_ms is not None and (not math.isfinite(exposure_ms) or exposure_ms <= 0):
            raise ValueError("海康曝光时间须为正数，单位毫秒。")
        self.exposure_ms = exposure_ms
        self.sdk_dir = sdk_dir
        self.cam = None
        self.stack = ExitStack()

    def _device(self):
        m = self.sdk
        devices = m.MV_CC_DEVICE_INFO_LIST()
        _check(m.MvCamera.MV_CC_EnumDevices(m.MV_USB_DEVICE, devices), "枚举失败")
        matches = []
        for i in range(devices.nDeviceNum):
            device = ct.cast(devices.pDeviceInfo[i], ct.POINTER(m.MV_CC_DEVICE_INFO)).contents
            if device.nTLayerType != m.MV_USB_DEVICE:
                continue
            usb = device.SpecialInfo.stUsb3VInfo
            if _text(usb.chModelName) == self.model and (
                not self.serial or _text(usb.chSerialNumber) == self.serial
            ):
                matches.append(device)
        if not matches:
            raise RuntimeError(f"未找到指定的 {self.model}，请检查 USB 连接、驱动和序列号。")
        if len(matches) != 1:
            raise RuntimeError("匹配到多台海康相机，请填写唯一序列号。")
        return matches[0]

    def _configure(self, cam):
        """现场触发与自动曝光策略保持不变。手动曝光只在本次会话中临时覆盖。"""
        mode = self.sdk.MVCC_ENUMVALUE()
        _check(cam.MV_CC_GetEnumValue("TriggerMode", mode), "读取触发模式失败")
        if mode.nCurValue:
            raise RuntimeError("相机已启用触发，请先确认是否可切换到连续取流。")
        if self.exposure_ms is None:
            return
        _check(cam.MV_CC_GetEnumValue("ExposureAuto", mode), "读取自动曝光模式失败")
        if mode.nCurValue:
            raise RuntimeError("相机已启用自动曝光，请取消采集端手动曝光配置。")
        old = self.sdk.MVCC_FLOATVALUE()
        _check(cam.MV_CC_GetFloatValue("ExposureTime", old), "读取曝光失败")
        value = self.exposure_ms * 1000.0
        if not old.fMin <= value <= old.fMax:
            raise RuntimeError(f"曝光时间超出范围，支持 {old.fMin / 1000:g} 至 {old.fMax / 1000:g} 毫秒。")
        if value != old.fCurValue:
            _check(cam.MV_CC_SetFloatValue("ExposureTime", value), "设置曝光失败")
            self.stack.callback(lambda: _check(cam.MV_CC_SetFloatValue("ExposureTime", old.fCurValue), "恢复曝光失败"))

    def __enter__(self):
        if self.cam is not None:
            raise RuntimeError("海康相机已打开。")
        self.sdk, _, _ = _sdk(self.sdk_dir)
        m = self.sdk
        try:
            _check(m.MvCamera.MV_CC_Initialize(), "初始化失败")
            self.stack.callback(m.MvCamera.MV_CC_Finalize)
            cam = m.MvCamera()
            _check(cam.MV_CC_CreateHandleWithoutLog(self._device()), "创建句柄失败")
            self.stack.callback(cam.MV_CC_DestroyHandle)
            _check(cam.MV_CC_OpenDevice(m.MV_ACCESS_Exclusive, 0), "打开失败，请关闭独立预览或其他占用程序")
            self.stack.callback(cam.MV_CC_CloseDevice)
            self._configure(cam)
            _check(cam.MV_CC_StartGrabbing(), "启动采集失败")
            self.stack.callback(cam.MV_CC_StopGrabbing)
            self.cam = cam
            return self
        except BaseException:
            self.stack.close()
            raise

    def __exit__(self, *_):
        self.cam = None
        self.stack.close()

    def read(self, timeout=4000):
        """复制整帧后立即交还 SDK 缓冲区，上传线程可以独立压缩和缩放图像。"""
        if self.cam is None:
            raise RuntimeError("海康相机未打开。")
        m = self.sdk
        frame = m.MV_FRAME_OUT()
        _check(self.cam.MV_CC_GetImageBuffer(frame, timeout), "取图超时或设备断开，请检查 USB 连接")
        try:
            meta = frame.stFrameInfo
            w, h = int(meta.nWidth), int(meta.nHeight)
            size = w * h
            if not frame.pBufAddr or not 0 < size <= 25_000_000 or not meta.nFrameLen:
                raise RuntimeError("海康相机返回无效图像。")
            if meta.enPixelType == m.PixelType_Gvsp_Mono8:
                if meta.nFrameLen < size:
                    raise RuntimeError("海康相机返回的灰度图像不完整。")
                return Image.frombytes("L", (w, h), ct.string_at(frame.pBufAddr, size))
            # 非 Mono8 像素格式使用厂商 SDK 转换，避免直接按单字节解释高位深图。
            out = (ct.c_ubyte * size)()
            req = m.MV_CC_PIXEL_CONVERT_PARAM_EX()
            req.nWidth, req.nHeight = w, h
            req.enSrcPixelType, req.nSrcDataLen = meta.enPixelType, meta.nFrameLen
            req.pSrcData = ct.cast(frame.pBufAddr, ct.POINTER(ct.c_ubyte))
            req.enDstPixelType = m.PixelType_Gvsp_Mono8
            req.pDstBuffer, req.nDstBufferSize = out, size
            _check(self.cam.MV_CC_ConvertPixelTypeEx(req), "转换像素格式失败")
            if req.nDstLen != size:
                raise RuntimeError("海康相机灰度转换结果不完整。")
            return Image.frombytes("L", (w, h), bytes(out))
        finally:
            _check(self.cam.MV_CC_FreeImageBuffer(frame), "释放图像缓冲区失败")
