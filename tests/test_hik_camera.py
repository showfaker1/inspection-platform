"""纯离线验证海康适配器，执行 python -B tests/test_hik_camera.py，不调用厂商 DLL。"""

import ctypes as ct
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, call, patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1]), *sys.path]):
    from client import hik_camera as hik


class Device(ct.Structure):
    """只提供设备匹配所需的 SDK 字段。"""

    _fields_ = [("nTLayerType", ct.c_int), ("serial", ct.c_char * 16)]

    @property
    def SpecialInfo(self):
        return NS(stUsb3VInfo=NS(chModelName=b"MV-CS200-10UM", chSerialNumber=self.serial))


class HikCameraTests(unittest.TestCase):
    def setUp(self):
        self.cam = Mock()
        for name in ("CreateHandleWithoutLog", "OpenDevice", "GetEnumValue", "GetFloatValue",
                     "SetFloatValue", "StartGrabbing", "GetImageBuffer", "FreeImageBuffer"):
            getattr(self.cam, "MV_CC_" + name).return_value = 0
        self.devices = [ct.pointer(Device(4, b"A1"))]
        self.raw = (ct.c_ubyte * 4)(1, 2, 3, 4)
        self.frame = NS(stFrameInfo=NS(nWidth=2, nHeight=2, nFrameLen=4, enPixelType=1), pBufAddr=self.raw)
        self.mode = NS(nCurValue=0)
        self.factory = Mock(return_value=self.cam)
        self.factory.MV_CC_Initialize.return_value = 0
        self.factory.MV_CC_EnumDevices.return_value = 0
        sdk = NS(
            MvCamera=self.factory, MV_USB_DEVICE=4, MV_ACCESS_Exclusive=1,
            MV_CC_DEVICE_INFO=Device, PixelType_Gvsp_Mono8=1,
            MV_CC_DEVICE_INFO_LIST=lambda: NS(nDeviceNum=len(self.devices), pDeviceInfo=self.devices),
            MVCC_ENUMVALUE=lambda: self.mode, MV_FRAME_OUT=lambda: self.frame,
            MVCC_FLOATVALUE=lambda: NS(fMin=10, fMax=200000, fCurValue=5000),
        )
        replacement = patch.object(hik, "_sdk", return_value=(sdk, None, None))
        replacement.start()
        self.addCleanup(replacement.stop)

    def test_own_pixels_and_restore_exposure(self):
        with hik.HikCamera() as camera:
            image = camera.read()
            self.raw[0] = 9
            self.assertEqual(image.size, (2, 2))
            self.assertEqual(image.tobytes(), bytes([1, 2, 3, 4]))
        self.cam.MV_CC_FreeImageBuffer.assert_called_once_with(self.frame)
        self.assertEqual(self.cam.method_calls[-4:], [
            call.MV_CC_StopGrabbing(), call.MV_CC_SetFloatValue("ExposureTime", 5000),
            call.MV_CC_CloseDevice(), call.MV_CC_DestroyHandle(),
        ])
        self.factory.MV_CC_Finalize.assert_called_once()

    def test_exclusive_selection(self):
        self.devices.append(ct.pointer(Device(4, b"A2")))
        with self.assertRaisesRegex(RuntimeError, "多台"):
            with hik.HikCamera():
                self.fail("未指定序列号时应拒绝任意选机")
        self.cam.MV_CC_OpenDevice.assert_not_called()
        with hik.HikCamera(serial="A2", exposure_ms=None):
            self.assertEqual(self.cam.MV_CC_CreateHandleWithoutLog.call_args.args[0].serial, b"A2")
        self.cam.MV_CC_SetFloatValue.assert_not_called()

    def test_trigger_unchanged(self):
        self.mode.nCurValue = 1
        with self.assertRaisesRegex(RuntimeError, "触发"):
            with hik.HikCamera():
                self.fail("硬件触发模式不应开始采集")
        self.cam.MV_CC_SetFloatValue.assert_not_called()
        self.cam.MV_CC_CloseDevice.assert_called_once()

    def test_start_failure_restores_exposure(self):
        self.cam.MV_CC_StartGrabbing.return_value = 1
        with self.assertRaisesRegex(RuntimeError, "启动采集"):
            with hik.HikCamera():
                self.fail("启动取流失败")
        self.assertEqual(self.cam.MV_CC_SetFloatValue.call_args_list, [
            call("ExposureTime", 14000), call("ExposureTime", 5000),
        ])
        self.cam.MV_CC_CloseDevice.assert_called_once()

    def test_timeout_and_truncated_frame(self):
        with hik.HikCamera() as camera:
            self.cam.MV_CC_GetImageBuffer.return_value = -1
            with self.assertRaisesRegex(RuntimeError, "超时"):
                camera.read()
            self.cam.MV_CC_FreeImageBuffer.assert_not_called()
            self.cam.MV_CC_GetImageBuffer.return_value = 0
            self.frame.stFrameInfo.nFrameLen = 2
            with self.assertRaisesRegex(RuntimeError, "不完整"):
                camera.read()
            self.cam.MV_CC_FreeImageBuffer.assert_called_once()


if __name__ == "__main__":
    unittest.main()
