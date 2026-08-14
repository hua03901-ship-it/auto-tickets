# Auto Tickets

面向局域网的发票与订单审核工作台。当前版本使用万家琦试跑样本初始化审核数据，支持图片/PDF预览、自动匹配审核、人工拖拽或多选组合匹配，以及未匹配项目的分类确认。

## 当前能力

- 使用稳定文件 ID 提供订单图片和发票 PDF 源文件链接。
- 一张截图可以拆成多条逻辑订单。
- 匹配组支持一对一、一对多、多对一和多对多数据结构。
- 自动匹配与人工匹配分开标识，实时计算订单与发票金额差额。
- 未匹配订单、未匹配发票可以分别确认报销类型。
- 整批确认前检查未确认的匹配组和待分类项目。
- 发票模型和多模态模型可分别维护多个配置，同类模型仅允许启用一个。
- 模型凭据加密存入本地数据库，管理接口和页面不返回密钥明文。
- 审核台可读取 `数据存放/未分类/人员` 中的图片、PDF 与 ZIP，先复制至托管目录再识别。
- PDF 发票渲染后交给发票模型；订单截图可拆分为多笔逻辑订单，并按金额建立匹配建议。
- 默认禁止移动原文件；当前版本只处理托管副本和审核数据库。

## 启动

```powershell
.\run_dev.ps1
```

浏览器访问：<http://127.0.0.1:8000/>

模型管理后台：<http://127.0.0.1:8000/admin/models>

每个模型卡片上的“测试连接”会发送一个最小文本请求，用于验证 Base URL、模型名称和凭据，不会上传票据文件。

在审核台选择人员后，点击“识别未分类文件”即可创建新批次。此操作会把该人员未分类文件的托管副本发送给当前启用的模型；原始文件不会被移动。PDF 渲染器可通过 `PDFTOPPM_PATH` 指定 `pdftoppm.exe` 的绝对路径。

运行测试：

```powershell
.\.venv\Scripts\python.exe -m pytest
```

## 配置

模型服务优先在管理后台中配置。每一类可以保存多个配置，并通过“启用此配置”切换当前使用项。编辑模型时密钥字段留空会保留原凭据。

API Key、AccessKey Secret 等凭据使用 `runtime/model_credentials.key` 加密；该文件与数据库必须一起备份，丢失后已保存凭据无法解密。不要把真实密钥提交到版本库或发送到聊天中。

`.env` 仍用于数据目录、文件移动开关等进程级配置。复制 `.env.example` 为 `.env` 后在本机填写。

识别服务适配器尚未接入，以下环境变量属于早期预留配置：

- `RECOGNITION_PROVIDER`
- `VISION_API_BASE_URL`
- `VISION_API_KEY`
- `VISION_MODEL`
- `INVOICE_OCR_API_BASE_URL`
- `INVOICE_OCR_API_KEY`

系统当前使用 `RECOGNITION_PROVIDER=not_configured`。选择供应商后再实现对应适配器，不需要改动审核数据模型和前端界面。

## 安全开关

`ALLOW_FILE_MOVES=false` 是当前默认值。在完成目录规则、重名处理、回滚和端到端验收前，不应开启真实文件移动。

## 本地 PaddleOCR

项目支持使用本地 CPU 版 PaddleOCR 识别 PDF 发票，同时保留原有多模态模型处理订单截图。

依赖版本固定在 `paddlepaddle>=3.3.1,<3.4` 和 `paddleocr>=3.7,<3.8`。首次识别会下载 PP-OCRv5 mobile 中英文检测与识别模型到 `runtime/paddle-models`，后续使用本地缓存。

在模型管理后台添加发票模型配置：

- 配置名称：`本地 PaddleOCR CPU`
- 服务商：`paddleocr_local`
- Base URL、模型名、API Key、Secret Key：留空
- 勾选“保存后立即启用此配置”

Windows CPU 推理默认关闭 MKL-DNN，以规避部分 Paddle 3.3 模型的 oneDNN 算子兼容问题。订单截图仍需要一个已启用的多模态模型配置。
