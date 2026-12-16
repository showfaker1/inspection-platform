"""现场采集客户端。上传接口见 inspect_client.py，模拟样例见 demo.py。

两类数据来源共用 InspectClient。现场程序可接入 cameras 的多路取帧逻辑，
模拟程序由 demo 生成零件样本和模型，再由 feed 周期上报预览与传感器读数。
客户端通过 HTTP 与后端通信，无需访问业务数据库或持有对象存储密钥。
"""
