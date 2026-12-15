# HyperADE QR SVG

Python 3.10+ 标准库，用于离线生成 QR Code Model 2。将本目录加入 Python 导入路径后使用：

```python
from hyperade_qr import encode_matrix, mobile_connect_qr, render_svg

matrix = encode_matrix("你好", ec_level="Q")
svg = render_svg("你好", light="white")
bundle = mobile_connect_qr("100.100.10.2", 8080, ec_level="M")
```

- `encode_matrix` 支持版本 1–10、纠错级别 L/M/Q/H，默认选能容纳数据的最小版本。返回的 `modules` 是从上到下、从左到右的布尔矩阵。字符串以 UTF-8 字节编码，无 ECI 扩展；仅按默认字符集解释字节的扫描器可能无法正确显示非 ASCII 文本。传入 `bytes` 时逐字节保留。
- `render_svg` 用一条路径绘制所有暗色模块，每行相邻暗模块合为一段。默认安静区 4 模块，背景透明；可传 CSS 十六进制颜色或基本命名色，标题会做 XML 转义。
- `build_mobile_connect_url` 和 `mobile_connect_qr` 默认只生成不带票据的私网地址，示例 URL 为 `http://100.100.10.2:8080/`。主机必须是 IP 字面量，端口必须是整数。默认只接受环回、RFC1918 或 Tailscale 地址；公网单播须显式使用 `scheme="https", allow_public=True`。
- Hub 的 `GET /api/onboarding/qr` 不发放浏览器票据，也不改变监听地址或访问权限。手机需能通过受信网络直达 Hub。单独调用库时，可选票据须为 64 位 ASCII 十六进制，默认仅允许在环回地址使用。请勿分享或记录带票据的 URL 和二维码。
- 自带矩阵验收测试：独立读取格式/版本、解掩码、逐块验证 Reed–Solomon syndrome 并还原原始字节；SVG 用标准库 XML 解析器校验。
