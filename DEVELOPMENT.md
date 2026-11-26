# 开发档案 · 怪兽牌组 / SummonDeck

| 项 | 值 |
|---|---|
| 版本 | 1.11.1 |
| 归档日期 | 2026-11-21 |
| 运行环境 | Windows 10 · ComfyUI 0.45.3 · Python 3.10.11（整合包内置）· RTX 3060 Ti 8G |
| 插件目录 | `ComfyUI/custom_nodes/ComfyUI_SummonDeck/` |
| 数据目录 | `ComfyUI/user/default/character_workbench/`（**与原名一致，故意没改**） |

---

## 1. 它要解决什么

AI 出图里最烦的不是画得难看，是**同一个人画两次就变脸**。

拆开看有三个原因，本插件对每一个都有对应手段：

| 漂移原因 | 表现 | 这里的解法 |
|---|---|---|
| 参考图角度不够 | 只有正面，出侧面全靠模型猜 | AI 补图：一个角度一张，补齐正面 / 侧面 / 背面 / 特写 |
| 身份描述不可靠 | 写两百字外貌，模型当成氛围词 | 参考图直接编进条件，文字只作补丁 |
| 每次手动拖图 | 换一个工作流就得重新找图、重新接 | 卡片 + `@卡名`，参考图和设定块自动进 batch |

核心命题：**一张卡 = 一个可复用的身份锚点**。

---

## 2. 名字

- 中文：**怪兽牌组**（游戏王怪兽卡的梗 —— 卡要召唤到场上才起作用）
- 英文：**SummonDeck**（summon + deck）
- 节点显示名：`🎴 怪兽牌组 · SummonDeck`
- 节点分类：`怪兽牌组`

**内部标识全部保留旧名**，这是刻意的：

| 标识 | 值 | 为什么不改 |
|---|---|---|
| 节点类型名 | `CharacterWorkbench` | 它是已存工作流里的标识，改了老工作流的节点会变红 |
| HTTP 前缀 | `/character_workbench` | 改了前端全部接口 404 |
| 存储目录 | `user/default/character_workbench/` | 改了现有多张卡的图全部找不到，还得写迁移 |

结论：**对外换名字，对内留标识**。文件名、目录名、显示名都可以变，只有这三样别动。

---

## 3. 五条设计原则

1. **卡片是唯一真相。** 所有补图都以 `main` 为参考，所有 `@` 都从库里取。不做"临时改一下"的旁路。
2. **`@` 只认台上的卡。** 卡库可以是几百张，工作台永远只有几张 —— 否则 `@` 的时候要翻半天。
3. **手动与 AI 平权。** 手里有现成图就不该被迫等模型。两条路产物落同一个位置，只是标 `source=upload` / `source=supplement`。
4. **面板可以关，任务不能停。** 一张要跑 4 分钟，手滑关面板不该丢任务。任务在服务端，界面只订阅。
5. **8G 显存优先。** 宁可慢不要炸：任务串行、20 步、参考图限长 1536、缩略图 512。

---

## 4. 模块职责

| 文件 | 职责 | 关键点 |
|---|---|---|
| `__init__.py` | 注册节点、挂载 HTTP 路由 | `WEB_DIRECTORY = "./js"` |
| `nodes.py` | 主节点：解析 `@`、拼设定块、组参考图 batch | 输出 11 路：batch / 提示词 / 对照 / 张数 / 原始提示词 + **参考图1..6 单路**（不 pad，给一路吃一张的模型） |
| `server.py` | 全部 HTTP 接口（卡库、上传、补图、预设） | `PREFIX = "/character_workbench"` |
| `storage.py` | `library.json` 读写、资源目录、缩略图 | 并发用 `mutate()` 串起来 |
| `presets.py` | 预设定义、`VIEWS`、`VIEW_GUIDES`、提示词组装、`apply_inject` | 视图文案与喂模型的指令**同源** |
| `preset_store.py` | 用户在画布上改过的预设覆写 | 内置基线 + `presets/<id>.json` 两层 |
| `runner.py` | 任务队列、提交 `/prompt`、轮询、入库 | 内存任务表 `JOBS`，单任务串行 |
| `studio.py` | **傻瓜模式**：模型盘点/分类、recipe（配方）、拼 API 图、任务、存成卡 | 不碰画布，只依赖 ComfyUI 自带节点；`/character_workbench/studio/*` |
| `probe.py` | 探测本机模型 | 读 safetensors 头里的层命名，不猜文件名 |
| `sheet_templates.py` | 整表模式的触发句模板 | 触发句不能动，只换身份条目 |
| `workflow_io.py` | UI 格式 workflow → API prompt | 预设存的是 UI 格式，提交要 API 格式 |
| `js/cw-core.js` | 接口封装、全局 store、样式注入 | 样式路径从 `import.meta.url` 推导 |
| `js/cw-workbench.js` | 节点内嵌创作台 | `beforeRegisterNodeDef` 注入 |
| `js/cw-library.js` | 全屏卡库 + 编辑抽屉 | 双击进编辑，单击是上台 |
| `js/cw-newcard.js` | 新建卡流程 | 只问名字和底稿 |
| `js/cw-supplement.js` | AI 补图面板 | 视图缩略图卡 + 悬停双入口 |
| `js/cw-crop.js` | 微信式裁切器 | 框固定、图能动 |
| `js/cw-wfedit.js` | 把预设载入画布编辑 | 快照 / 还原画布 |

---

## 5. 数据模型

```
user/default/character_workbench/
    library.json                 卡片 / 分类 / 工作台 / 快捷按钮 / 设置
    assets/<cardId>/
        main.png                 底稿
        thumb.jpg                底稿缩略图（最长边 512）
        e_<hash>.png             补充图（AI 补图 + 手动上传）
        th_<hash>.jpg            补充图缩略图
    presets/<presetId>.json      用户改过的预设覆写
```

单张卡：

```json
{
  "id": "c_bb2ee05b1b",
  "name": "丫丫",
  "main": "c_bb2ee05b1b/main.png",
  "thumb": "c_bb2ee05b1b/thumb.jpg",
  "identity": "亚裔女性，年轻女性，18岁",
  "variable": "服装",
  "detail": "长段设定，只影响提示词，不做参考图",
  "extras": [
    {
      "file": "c_bb2ee05b1b/e_36cf1ab1.png",
      "thumb": "c_bb2ee05b1b/th_36cf1ab1.jpg",
      "label": "面部特写",
      "view": "face",
      "source": "supplement",
      "presetId": "qwen_edit",
      "seed": 756833805,
      "createdAt": 1794385641472
    }
  ]
}
```

`extras` 里这几个字段是整个补图体验的地基：

- `view` —— 属于哪个角度。**同一个 view 只留一张**，再补就是替换。
- `source` —— `supplement`（AI 出的）/ `upload`（手动传的）。两者可靠性不一样，界面必须分开标。
- `seed` + `presetId` —— 「重跑这张」靠它，不依赖内存里的任务记录，隔天重启照样能重跑。
- `createdAt` —— 同时用作缩略图的 cache busting。

---

## 6. 关键决策与取舍

| 决策 | 为什么 | 放弃了什么 |
|---|---|---|
| 用 Qwen 参考图编辑，不做 IPAdapter / InstantID | 模型原生吃 `images.image_1`，脸型发型服装一起跟，不用额外挂一堆节点 | 换模型就得重配链路 |
| 图进条件，文字只当补丁 | 长段外貌描写会把人物往"描述中的样子"拉，反而更漂 | 纯文字方案的可移植性 |
| 补图预设分 `set`（逐张）和 `sheet`（整表） | 逐张可以单张重跑；整表一次画完，格与格联合生成，拆不开 | 整表模式不能单格重跑 |
| 同一角度覆盖而不是追加 | 一个角度堆三张，用户自己都分不清哪张是当前的 | 想保留多个版本得另想办法 |
| 补图面板做成全屏浮层，不塞进编辑抽屉 | 抽屉宽 400px，装不下缩略图和结果列表 | 层级多一层 |
| 视图用缩略图卡，不用文字行 | "侧面全身"四个字说不清该长什么样，图一眼就懂 | 一行一个角度时能塞更多引导文案（现在压到 2 行） |
| 视图操作做成**悬停浮出** | 默认画面干净，只有鼠标过去才出「AI 补这张 / 手动上传」 | 触屏要单独用 `@media (hover: none)` 常显 |
| 任务表放内存 | 8G 卡本来就只能跑一个，持久化收益极低 | 重启后"正在跑的任务"查不到（已入库的图不受影响） |
| 面板只有 ✕ 能关 | 以前点面板外就关，误触一次三分钟白等 | 少一处快捷关闭（Esc 仍可） |

---

## 7. 踩过的坑（技术）

**缩略图孤儿。** 删除补充图时只 `unlink()` 了原图，`th_*.jpg` 留在盘上。`extra/delete` 和 `asset/delete` 都改成 file + thumb 一起删。同角度替换时同样要删两样。

**裁切器的比例按钮写死 3:4。** 传 1:1 进来时框是方的、按钮却亮着 3:4，用户以为没生效又手点一次，反而把比例改掉。改成按 ratio 精确匹配；传 `aspect: 0`（原图比例）时点亮「原图比例」，否则一排按钮全灭。

**AI 补图面板点外面就关。** 表单长、跑一张 4 分钟，手滑点一下就没了。删掉 `mask` 上的 mousedown 关闭，只留 ✕ 和 Esc（跑着的时候 Esc 先拦一句）。

**关掉再打开又重新跑一遍。** 新面板 `job = null` 不查后端。补了 `/supplement/active` 接口，打开时若有在跑的任务就用 `watch()` 接回去，按钮直接变「取消」。

**跑完了但看不见成果。** 结果区默认 `display:none` 且从不读 `card.extras`，用户不知道上次补的图还在。补了「已补过的图」区块；现在更进一步——视图卡上直接显示该角度的图。

**首屏看不到重点。** 每张卡高 293px 时，一行五张把「已补过的图」挤出可视区。缩略图从 3:4 改成 4:5，面板高度 `min(calc(100vh - 40px), 820px)`，区块顺序调成「做法 → 视图 → 已补过 → 本次结果 → 身份描述」。

**视图行全铺橙底像报警。** 默认全勾时五行全橙，看着像全在报错。改成「没勾的变淡（opacity .58）」，勾选态只在左上角画一个橙勾。

**Windows 下 Git Bash 路径与原生 Python 不互通。** `/tmp/x.json` 在 bash 里能读写，`D:/ComfyUI/venv/Scripts/python.exe` 读不到。跨语言传文件一律用 `C:/Users/.../AppData/Local/Temp/` 这种绝对 Windows 路径。

**全屏浮层被别人的按钮戳穿。** 大图查看器给 `z-index: 12900` 看着够高，实测标题栏仍被一个「Models」按钮压住 —— 那是别的工作流插件用 Chakra portal 挂的常驻浮层，`z-index: 9999999`。生态里没人遵守同一套层级，全屏模态只能给到 `2147483000`。教训：**z-index 不要跟 ComfyUI 自己比，要跟装了哪些插件比**。

**Esc 监听挂错层会被自己人吃掉。** 补图面板在 `document` 捕获阶段监听 Esc（跑任务时先拦一句）。大图查看器如果也挂 `document`，因为同节点捕获监听按注册顺序执行，后注册的收不到已经 `stopPropagation` 的事件 —— 按 Esc 会把整个面板关掉。挂到更外层的 `window` 捕获阶段才能先吃掉。

**手写工作流 JSON 会被前端重新排序。** 给 H3 的 `ref_image_1` 后面插两个 autogrow 插槽，前端加载时把它们挪到输入列表末尾，于是后面所有 `target_slot` 整体错位 —— 「提示词」那根线会静默消失（`graphToPrompt` 里 `prompt` 变成空串，不报错）。两条规矩：
1. **autogrow 插槽只能追加在输入数组末尾**，不要插在中间；
2. **widget 转成的输入（prompt/width 这种）必须显式写 `input.link` 和 `origin.outputs[n].links`**，只靠 links 数组里那条记录，前端不认。
最省事的做法是别手写：用前端 API `node.connect(...)` 连好后 `app.graph.serialize()` 导出。

**「一路一张」的节点会把 batch 当第一张用。** `MiniMaxH3ReferenceToVideo` 里是 `_resize(img[:1], ...)`，一个 batch 接进 `ref_image_0` 只会用第一张。所以多卡不能靠 batch，必须给单独出口 —— 而且单独出口不能复用 batch 的预处理（batch 要求同尺寸，会补灰边）。

---

## 8. 性能基线（本机实测）

| 项 | 数值 |
|---|---|
| Qwen 参考图编辑 | 832×1216 · 20 步 · cfg 1.0 · euler/simple ≈ **241 秒 / 张** |
| 并发 | **1**（8G 显存下并行会炸，排队是刻意的） |
| 参考图上限 | 长边 1536（再大对模型没帮助，只拖慢上传） |
| 缩略图 | 最长边 512，`th_*.jpg` |
| 插件体积 | 约 658 KB（不含用户资源） |

跨年龄压力测试（同一张参考图、只换 prompt，5 张）：231 / 241 / 241 / 241 / 246 秒，稳定在 4 分钟量级。

---

## 9. 版本演进

| 版本 | 内容 |
|---|---|
| 1.0 | 卡库 + 工作台 + `@` 引用 + 设定块 |
| 1.1 | AI 补图（Qwen 参考编辑 / FLUX2 整表 / Krea2 整表）、预设探测、画布内改工作流 |
| 1.2 | 补图面板：多视图、角度引导、手动上传走裁切、同角度覆盖、任务接回、删除连带缩略图 |
| **1.3** | **改名 怪兽牌组 / SummonDeck；视图改缩略图卡 + 悬停「AI 补这张 / 手动上传」；抽屉「＋」也走裁切；裁切比例按钮修原图比例态** |
| 1.3.1 | 缩略图点开看大图（← → 翻页、1:1 实际像素、Esc 只关大图）；底部「保存」写回身份描述，关面板自动落盘 |
| 1.3.2 | 修「移除补充图跳回页首」（重建抽屉时保存/恢复 scrollTop） |
| 1.4.0 | 编辑抽屉封面常显按钮（裁切换图 / AI 重画）；补图面板改「加入队列」+ 一起补 N 个 + 单格红叉取消；结果区实时预览；快速参考图（拖/粘、`@参考N`、用完即扔） |
| **1.5.0** | **节点多出「参考图1..6」单路输出（原比例、不补灰），直连 H3 ref2va 这类一路吃一张图的模型；节点头部加「引用标记」下拉（`image {n}` / `<Picture {n}>` / `图{n}`），按节点选而不是全局一套** |
| 1.5.1（预设） | Qwen 两个预设（`qwen_edit` 补图 / `qwen_t2i` 底稿）内置 `(QWEN)NSFW Qwen by TheseAlpacas V2` LoRA，强度 0.8，接在 `UNETLoader` 与 `QwenImage21Cache` 之间。只动预设，不动 JS/Python 逻辑 |
| **1.5.2（修复）** | **`workflow_io.ui_to_api` 的 autogrow 序列化从点号路径改成嵌套 dict。ComfyUI 0.45 起 `"images.image_1"` 不报错也不生效，参考图被静默丢弃 —— 所有补图实际是纯文生图。`api_to_ui` 两种格式都读，老画布不用重存** |
| 1.5.2（预设） | 底座换 `qwen-image-2.1-step90000-FP8-comfy`，cfg 1.0 → **3.0**（这个底座 cfg<1.5 会糊成一片、脸熔掉）；`need.patterns` 改成按优先级排序，当前主用模型写最前面，避免默认挑到同族的 14G bf16 版本 |
| **1.5.3（回退 + 修根因）** | 底座退回 `(Qwen2.1)redqw21UNLOCKED...V1T2I_bf16`，**移除 LoRA**，cfg 回 1.0 / 20 步。**关键：编码节点由 `TextEncodeQwenImage21`（`images` 参数）改成 `TextEncodeQwenImageEdit`（`image` 入口）** —— 实测前者在纯 T2I 权重上条件被完全忽略，参考图等于没接（给黑发白裙女孩，出图变蓝衬衫男人）；后者身份/发型/服装全保住。预设新增节点 11 做负向（cfg 1.0 不参与计算），`need.patterns` 首选 `*redqw21*` |
| **1.5.4（多图 + 失效保护）** | ① **`_quick_cards` 给失效文件打 `missing`，`run()` 里把它们从 entities 剔除** —— 之前文件不在了仍占一个编号，`paths` 却不含它，导致后面所有 `image N` 整体前移（实测构图图失效时，`image 1` 变成台上的怪物，整张图跟着跑偏）。② 前端 `syncHighlight` 改成扫描**所有** `@xxx`：认得出的上色，认不出的标红 + 波浪线；临时图 `onerror` 时置 `ref.broken`，不再上色。③ 画布工作流 `Qwen2.1-redqw · 角色卡参考出图.json` 改 `TextEncodeQwenImageEditPlus` + 参考图1/2/3 三路，提示词从「原始提示词」改接「提示词」，新增 `StringConcatenate` 固定说明（image 1 只借场景、不借人脸）|
| **1.5.5（姿势参考 + 单入口）** | ① 提示词入口收敛成一处：编码节点 `prompt` 控件清空（由连线接管）、`String Concatenate` 折叠并改名「① 姿势/环境替换说明 · 自动拼接，别改」，说明栏顶部写清「只在这个节点写」。② 固定说明改成正向位置指定（`draw image 2 exactly where the man stands, same pose`）—— 原来写「不要出现原图的人」这种否定句模型直接无视，1600 宽下会把照片里的爸爸画回来。③ 追加 `hair/clothing/accessories come ONLY from the character references`，解决女孩沿用参考图黄裙 + 蓝书包的问题。④ 默认画幅降到 1024×640 / 12 步：实测同提示词 1024 三次全部干净、1600×992 两次都出残影（画布越大越照搬参考照片），大图改走 ReCaVSR 超分 |
| **1.5.6（场景参考内置）** | ① **固定说明搬进节点**：新增 `build_scene_block()`，按引用关系生成通用替换说明（image 1 定构图/机位/光线/姿势，image 2..N 顶掉照片里的人，外观只认角色卡），**不含任何具体外观/性别/姿势细节** —— 换照片、换卡都不用改。② `resolve_prompt()` 新增 `priority` 参数：场景参考开启时把场景图整体提到最前，**`@参考1` 写在第几个都行**，编号不会再因为 `@` 顺序反了而错位。③ 节点头部新增 **☑ 场景/姿势参考** 开关（payload `scene`，默认关，视频工作流不受影响）。④ 画布工作流删掉 `StringConcatenate` 固定说明节点，提示词直连 `TextEncodeQwenImageEditPlus.prompt`，只剩一个输入框。⑤ 前端补 `.cw-scene-row` 样式，`MIN_CONTENT_HEIGHT` 440 → 466 |
| **1.11.1（修复：排队任务丢参考图）** | 现象：快速参考图「生成 → 删掉换下一张」循环，排到后面几个任务突然变成无参考图的文生图。原因：点 × 时立刻 `unlink()` 图片文件，但已排队的任务执行时才按文件名读 —— 文件没了，节点把它当失效跳过。修复：`/quick/ref/delete` 先扫 `PromptServer.prompt_queue`（运行中 + 排队中）的 prompt JSON，只要还有任务引用就先保留文件（返回 `kept:true`），队列空了再正常删。实测：两张不同参考图各排一个任务、排完立刻删两张 → 文件保留，产出 B 精确复现城市夜景参考（白狐加在天际线前）。 |
| **1.11.0（分类 tab / 卡片拖拽 / 多段合成）** | ① 工作室角色卡分类从「分组」改成**卡片上方 tab**（全部 + 各分类，带数量），点一下过滤。② 分镜卡片右下角加拖拽把手：同时改卡片宽度（200~560）和视频预览高度（110~500），存进分镜；提示词框继续用原生 `resize: vertical`。③ `.cw-board` 加 `min-height:320px`，避免工具栏/合成条把分镜区挤成一条。④ 多选合成：分段左上角勾选框（按勾选顺序编号），`/studio/compose` 用 imageio-ffmpeg 的 ffmpeg 先 concat+copy、失败再重编码；实测两段 320×416/362 帧 → 724 帧 4.84MB。 |
| **1.10.2（提示词可拉伸 + 卡分类）** | ① 工作室主提示词框和每段提示词框都去掉 `max-height` 上限，`resize: vertical` 可拖右下角拉大拉小（最小高度下调到 64/44px）。② 「我的角色」按卡库分类分组：分类色点 + 名字 + 数量，空分类不显示，没有分类的归到「未分类」。③ 新建角色表单加了分类下拉，`/studio/card` 收 `categoryId`（实测建到「场景」分类成功）。 |
| **1.10.1（视频自定义尺寸）** | 视频分镜的「清晰度 240/320/480p」换成和图片一样的**比例 + 宽高输入 + 锁比例**：比例 chip 按当前宽度换算高度，锁上时改一边另一边自动跟，取消自由填（32 对齐，256~2048）。分镜里存 `width/height/locked/ratio`，老分镜只存 `res` 的自动补算。实测 640×352 / 2 秒 / 4 步 = 190.7 秒，成片确实是 640×352。 |
| **1.10.0（LoRA 加载）** | ① 工作室图片/视频两条配方都加了 LoRA：最多 3 个，每个独立强度（0~2）。图片串在 `UNETLoader` → `QwenImage21Cache` 之间；视频排在自动加速 LoRA（turbo）后面，一起串成 `LoraLoaderModelOnly` 链。② `/studio/run` 收 `loras`，名字必须在本机 `loras` 列表里，否则直接报错（实测非法名被拒）。③ 图片的 LoRA 存草稿、视频的存在分镜里。④ 实测 H3 + `HMNSFW-Extreme-Realism`（0.8）+ 成年角色卡 芽纱（18 岁）：240p/2s/6 步，165.7 秒出片，画面正常。⑤ 注意：LoRA 是 H3 架构（`diffusion_model.blocks.*` + `audio_patch_proj`），挂到 Qwen 上不匹配。 |
| **1.9.0（视频工作台）** | ① 视频分镜接上工作台：`refs`（@ 的卡，最多 4 路 → `ref_image_0..3`）和 `guide`（起手帧 → AddGuide 钉第 0 帧）彻底分开 —— 这是「接力 + 角色一致」的正解。② 每段提示词支持 @，服务端用 `<Picture {n}>` 模板走 `nodes.resolve_prompt` + `build_desc_block`，和画布同规则。③ UI：台上卡片角标 + 工作台 chips（点段落提示词框后点 chip 插入该段）；视频模式卡片右下角「＋素材」把卡当起点。④ 段卡底部显示「起手：上一段尾帧 · 角色：N 个」。⑤ 实测：浪客卡 + 狐狸素材，段1/段2 各 130~155 秒（240p/2s），角色一直对、段2 首帧接段1 尾帧。 |
| **1.8.0（工作室工作台 + @）** | ① 工作室接上画布同一套工作台：侧栏点卡 = 上台/下台（`store.toggleStage`），台上角标「台上」。② 图片配方加「工作台」行：chips 点一下插 `@名字`；`/studio/run` 收 `workbench`，服务端直接调 `nodes.resolve_prompt` + `build_desc_block` —— **@ 顺序=参考图编号、身份锚定自动拼**，和画布节点完全同规则。③ 多角色走 `TextEncodeQwenImageEditPlus` 的 image1..3（最多 3 路）。④ 参考图与工作台并存时：提示词里没 @ 优先用手动参考图，有 @ 走卡片。⑤ 实测：@浪客+@糯米 雪夜牵手（118 秒）；UI 上台/插 @ 正常。 |
| **1.7.1（工作室角色入口）** | ① 工作室侧栏加「我的角色」：卡库缩略图网格，点一张就把它放进参考图（图片配方）或追加成素材节点（视频分镜）。② 「＋ 新建角色」：填名字 + 选图 → 直接建正式卡（`/studio/card`），和 `@` 体系共用。③ `/studio/ref-from-card` 把卡片底稿塞进 input 当参考。④ 实测：19 张卡渲染正常，点卡进参考、新建卡均通过。 |
| **1.7.0（视频分镜 + 锁比例）** | ① `h3_video` recipe：H3 参数化（分辨率档/段长/步数/参考图），走 `MiniMaxH3AddGuide` 把参考图**钉成第 0 帧** —— 没有它，接力只是"主体一致"，构图会重新洗牌（实测对比：段B首帧 vs 段A尾帧）。② 工作室加**分镜树**：一个框=一段，`＋接一段` 接力，同一框多次=分叉（按列排、按颜色区分）；每段有自己的提示词、视频、状态；分镜存 localStorage。③ 图片尺寸改成**比例预设 + 锁比例**：勾上时改一边另一边按比例自动算，取消自由填。④ `studio/frame` 抽尾帧（cv2），修了 subfolder 拼路径的 bug。⑤ 实测：2 秒 / 240p / 6 步，单段约 110~120 秒；段A→段B 接力首尾帧基本重合。 |
| **1.6.0（傻瓜模式 / 工作室）** | ① 新增 `studio.py`：**不碰画布**，在服务端拼 API 图直接提交。模型盘点读 safetensors 头分类（主模型 / 视频模型 / CLIP / VAE / LoRA + 家族 + 量化），qwen 家族自动配齐 unet/clip/vae。② recipe 机制：`qwen_image`（有参考图=编辑，没有=文生图），参数只暴露尺寸/步数/张数/种子。③ 接口 `/character_workbench/studio/{models,run,job,upload,save,cancel}`。④ 前端 `cw-studio.js`：工作室浮层 + **侧边栏「怪兽牌组」入口**（不用建节点也能开），结果可「存成卡」直接进卡库。⑤ 实测：1024×640 / 12 步，狐狸参考图改图 ~43 秒（热）；文生图 ~32 秒。⑥ 视频可行性：H3 现有工作流 240p / 48 帧 / 6 步 = 448×256·2.3 秒，131 秒出片 —— 路线通，recipe 留到 1.7 |

---

## 10. 已知边界

- **补图任务记录只在内存。** 重启 ComfyUI 后查不到"正在跑的任务"，但已入库的图还在，「重跑这张」照样能用（靠 extras 里的 `presetId / seed`）。
- **同时只能跑一个任务。** 队列是刻意的。
- **整表模式不能拆格重跑。** 格与格是联合生成的，单独重画一格必然接不上。
- **视角强度取决于 prompt 里的特征强度。** 实测：写 `a few grey strands`（几缕白发）会被完全忽略，写 `silver-white short hair` 才生效。改年龄、改状态时要用**看得见的强特征**。
- **四分之三侧容易不够 45°。** 想稳就在提示词里把角度写死，或换种子重跑。
- **`t2i` 预设不出现在补图面板。** 它只用于新建角色时画底稿。

---

## 11. 怎么验证（调试方法）

没有测试框架，全靠 CDP 驱动真实页面：

1. `msedge --headless=new --remote-debugging-port=9350 --user-data-dir=<temp> http://127.0.0.1:8188`
2. WebSocket 连 `webSocketDebuggerUrl`，用 `Runtime.evaluate` 执行真实 DOM 操作
3. **文件上传**：headless 下 `DOM.setFileInputFiles` 无效（`files.length` 仍是 0）。可行做法是 hook `HTMLInputElement.prototype.click`，用 `DataTransfer` 造 `FileList` 塞进 `input.files` 再派发 `change` —— 除了"用户选文件"这一步，后面全是真实链路。
4. **裁切框是否画对**：扫白色框线（亮度 > 200）的外接矩形。遮罩是 58% 半透明黑，绝对阈值会误判（白底 255 压完正好 113）。
5. **悬停态**：CSS `:hover` 用合成事件触发不了，必须 `Input.dispatchMouseEvent` 真移鼠标，再读 `getComputedStyle(...).opacity`。
6. 验证完务必清场：删除测试补图，确认 `extras` 归 0、目录里只剩 `main.png` + `thumb.jpg`。

---

## 12. 目录

```
ComfyUI_SummonDeck/
├── __init__.py
├── nodes.py
├── server.py
├── storage.py
├── presets.py
├── preset_store.py
├── runner.py
├── probe.py
├── sheet_templates.py
├── workflow_io.py
├── README.md               使用说明
├── DEVELOPMENT.md          本文件
├── presets_ui/             内置预设（UI 格式 workflow）
│   ├── qwen_edit.json
│   ├── flux2_sheet.json
│   ├── krea_sheet.json
│   └── qwen_t2i.json
└── js/
    ├── style.css
    ├── cw-core.js
    ├── cw-workbench.js
    ├── cw-library.js
    ├── cw-newcard.js
    ├── cw-supplement.js
    ├── cw-crop.js
    └── cw-wfedit.js
```
