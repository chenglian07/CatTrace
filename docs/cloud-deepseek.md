# 云端视觉复核（DeepSeek `deepseek-flash`）

本地 Pi 4 / RK3399 都没有 NPU，跑不动大模型；把「看一眼、说清楚」交给云端多模态模型，
本地只保留轻量的特征库比对（`modules/catface/gallery.py`）。两者**互相复核**：

| | 本地 gallery | 云端 DeepSeek 视觉 |
|---|---|---|
| 回答 | 是哪只已建档猫（相似度 + 阈值三态） | 是不是猫 / 花色 / 是否剪耳 / 像档案里哪只 + 一句话描述 |
| 特点 | 离线、确定性、毫秒级（~1 次 ONNX 前向） | 联网、可解释、1.2~6.5s、约 830 tokens/次 |
| 定位 | **主结论**（投喂/档案判定以它为准） | **第二意见**（复核、补充描述；不一致时并列展示，不自动改判） |

> 别夸大：`deepseek-flash` 是通用视觉理解模型，不是猫脸 ReID 模型。它认「这只像不像参考照」
> 靠的是看图比对，个体识别精度不能当通用猫识别宣传。断网/超时一律 fail-closed（只记错误，不碰本地判定）。

## 1. 配置密钥

密钥只放本机配置文件，权限 600，**不要进 git**：

```bash
mkdir -p ~/.config/cattrace
printf 'DEEPSEEK_API_KEY=sk-你的key\nDEEPSEEK_MODEL=deepseek-flash\n' > ~/.config/cattrace/deepseek.env
chmod 600 ~/.config/cattrace/deepseek.env
```

优先级：显式参数 > 环境变量 `DEEPSEEK_API_KEY` > `~/.config/cattrace/deepseek.env`。
注意：在 Windows 上写文件再传到树莓派时容易带 `\r`（CRLF），读配置时已自动 strip；如果 curl 报
`Invalid header value ... \r`，执行 `sed -i 's/\r$//' ~/.config/cattrace/deepseek.env`。

## 2. 命令行

```bash
# 连通性测试（十几 tokens）
python -m modules.cloud.deepseek_vision check

# 单张猫图复核：带上档案库会把「待识别图 Q + 各猫参考照 1..N」拼成一张图发给模型
python -m modules.cloud.deepseek_vision analyze --image q.jpg --gallery models/cat_gallery.json
```

输出字段：`is_cat / cat_count / color / ear_notched(yes|no|unclear) / identity(名字|none|unclear) /
confidence / description / reason`，外带 `latency_ms / usage / used_refs`。

## 3. 接入实时服务

`scripts/pi_phone_demo.py` 启动参数：

| 参数 | 说明 |
|---|---|
| `--cloud deepseek` | 启用云端复核（默认 `off`） |
| `--cloud-interval 8` | 后台复核最小间隔秒数；**只在当前帧判定为猫时调用**，没猫会清空结果，省 token |
| `--cloud-model` | 覆盖模型名，默认 `deepseek-flash` |

- 后台 `cloud_loop` 独立线程，不占推理循环（云端 1~6s，本地 3s/帧，不能串在一起）
- 结果写入 `STATE["cloud"]` → `/stats` 的 `cloud` 字段 → 网页「云端复核」胶囊 + 说明框 + 画面左下角一行字
- 页面按钮「云端复核」/ `POST /cloud/analyze`（树莓派侧）；Flask 侧对应 `POST /api/cloud/analyze`
- 未配置 `DEEPSEEK_API_KEY` 或树莓派未启用 `--cloud deepseek` 时，上述接口返回 503，`/stats` 的 `cloud` 为 `null`

## 4. 接入猫档案网页

`app.py`：

- `POST /api/cloud/analyze`（multipart `image`）→ `{success, cloud, local}`，云端 + 本地 gallery 一起返回
- 手机识别页 `templates/mobile_recognize.html` 结果卡片上的「☁ 云端复核」按钮调用它，结果作为第二意见展示

## 5. 实测（2026-12-28，Pi 4 @ 10.1.41.171）

| 输入 | 本地 gallery | 云端复核 | 延迟 |
|---|---|---|---|
| q_1_咪咪/q0.jpg | matched 咪咪 0.95 | 咪咪 0.95（浅橘色长毛） | 2.2s |
| q_2_小黑/q1.jpg | matched 小黑 0.94 | 小黑 0.90（黑色） | 1.6s |
| q_3_雪球/q0.jpg | matched 雪球 0.97 | 雪球 0.95（纯白） | 6.8s |
| q_4_大橘/q1.jpg | matched 大橘 0.97 | 大橘 0.95（橘色虎斑） | 1.8s |
| unregistered/cat4.jpg（三花，未建档） | unknown 0.45 | none 0.85 | 1.8s |

成本：约 830 tokens/次（输入约 800 + 输出约 40），按 `deepseek-flash` 高峰价（输入 ¥2/M、输出 ¥8/M）
约 **¥0.002/次**；8s 间隔且画面一直有猫 ≈ 450 次/小时 ≈ ¥0.9/小时，空闲时段减半。录视频完全无压力。

## 6. 踩过的坑

1. **参考照拼图只算 384 tokens**：一次请求把 Q + 全部参考照拼成一张图，比逐张发便宜且便于模型对比。
2. **提示词里别给候选花色文字**：最初在参考照列表里写了「1 = 咪咪（橘白）、2 = 小黑（纯黑）…」，
   结果模型被名字带偏（看到虎斑也硬说「与纯黑不符」）。现在只给名字，并要求以外观为准。
3. **JSON Output**：`response_format={"type":"json_object"}` 要求提示词里出现 json 字样并给样例；
   返回 `content` 可能是空白（被过滤），代码里做了兜底报错。
4. **关闭思考模式**：`thinking={"type":"disabled"}`，否则默认 high effort 会慢很多且不能设 temperature。
5. **素材要对得上档案**：最初 2_小黑 / 3_雪球 用的是虎斑和黑白猫照片，被云端一眼看出「不像档案里的纯黑/纯白」；
   已换成真正的黑猫、白猫素材并重建 gallery。
6. **`ref_image` 参考照**：`gallery.py` 建档时把第一张图记进 `ref_image`（API 登记新猫会自动存
   `models/gallery_refs/cat_<id>.jpg`）；参考照数量与候选档案对不上时自动退回「纯文字候选」。
