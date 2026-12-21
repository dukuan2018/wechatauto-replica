# 设备请求配置与打包

在项目根目录的 `device-api.json` 中配置后台地址前缀和设备请求密钥：

```json
{
  "apiBaseUrl": "https://discount.yidaw.cn/prod-api",
  "cryptoKey": "填写与后台一致的32字节密钥的Base64"
}
```

`apiBaseUrl` 为所有后台接口共用的地址前缀，包含部署路径（例如 `/prod-api`），
不要填写具体接口路径、查询参数或片段；支持 HTTP/HTTPS，末尾斜杠会自动移除。
修改配置后重新启动软件生效。
`cryptoKey` 填写与后台参数 `wechat.helper.device.crypto.key` 相同的、32 字节密钥的 Base64 文本。
`device-api.example.json` 是配置模板，真实配置已加入 Git 忽略。

后台地址优先级：构造参数 `base_url` > 环境变量 `WECHAT_AUTO_API_BASE_URL` >
配置文件 `apiBaseUrl` > 默认地址 `https://discount.yidaw.cn/prod-api`。
旧配置未填写 `apiBaseUrl` 时继续使用默认地址；填写无效地址时会报错。

两个 PyInstaller 配置（单文件版、快速启动目录版）都会自动校验并包含
`device-api.json`。未配置密钥、密钥格式或长度无效、地址格式无效时停止打包，防止发布不可用的程序。

运行时密钥优先级：构造参数、环境变量 `WECHAT_AUTO_DEVICE_CRYPTO_KEY`、
EXE 同目录配置、打包内配置。源码运行使用项目根目录配置。最后兼容读取旧目录
`%LOCALAPPDATA%/WeChatFriendHelper/device-api.json`；用户不再必须自行创建该文件。
程序不从当前工作目录读取配置。高优先级文件无效时直接报错，不静默使用旧密钥。

发版前填写一次项目配置，再使用现有 spec 打包。目标电脑无需另外配置环境变量
或 AppData 文件。快速启动目录版需分发完整输出目录。

打包包含的共享密钥不能代替独立设备身份认证；接口继续使用 HTTPS 和服务端有效期校验。
