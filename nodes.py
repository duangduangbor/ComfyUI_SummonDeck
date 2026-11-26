"""怪兽牌组 —— 节点执行逻辑。

一条规则贯穿到底：**prompt 里 @ 出现的先后顺序，就是参考图的编号顺序**。
没被 @ 的卡不会进图（除非 prompt 里一个 @ 都没有，那就按工作台顺序全送）。
"""

from __future__ import annotations

import json
import re

import numpy as np
import torch

import folder_paths  # noqa: F401  保证在 ComfyUI 环境里导入

try:
    from . import storage
except ImportError:      # 某些加载方式下包上下文会丢
    import storage  # type: ignore

PLACEHOLDER = "\x01{}\x01"
PLACEHOLDER_RE = re.compile(r"\x01(\d+)\x01")

DEFAULT_DESC_TPL = "{ref} 是{name}。外观：{identity}。{variable}。"

# 多角色/多对象同框最容易出的问题：特征互相串。给它一句硬约束比堆形容词管用。
MULTI_HINT = "以上每个编号对应各自的参考图，请分别按对应图像还原，不要互相混用特征。"

# 「场景/姿势参考」模式用的序数词。只用来指代「照片里第几个人」，
# 不写「男人/女孩」这种具体身份 —— 那种写法换一张照片就失效了。
SCENE_ORDINALS = ("first", "second", "third", "fourth", "fifth", "sixth")

DESC_MODES = {"off", "core", "full"}

# 多路参考图出口的数量。视频模型（H3 ref2va、Wan 之类）每路只吃一张图，
# 所以除了「参考图」batch，还得给出「参考图1..N」单独出口，才能一张接一路。
REF_SLOTS = 6

# 空槽位的占位图。没接线时它不会被消费，接错了至少是张中灰，不会炸。
BLANK_IMAGE = torch.full((1, 64, 64, 3), 0.5, dtype=torch.float32)

# 引用标记写法：谁认哪种标记，就在节点头部那个下拉里选
TAG_PRESETS = ("image {n}", "<Picture {n}>", "图{n}", "图 {n}")


def _fmt(tpl: str, **kw) -> str:
    """用户手写的模板可能带奇怪的占位符，format 失败就原样返回，不让节点崩。"""
    if not tpl:
        return ""
    try:
        return tpl.format(**kw)
    except Exception:
        return tpl


def _clean_text(value) -> str:
    """压成一行。模型对换行不敏感，但换行会让描述看起来像多个段落。"""
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", value).strip()


def _tidy(line: str) -> str:
    """清掉占位符为空时留下的空壳：'外观：。' / '。。' / 行尾逗号。"""
    s = re.sub(r"[ \t]+", " ", line or "").strip()
    s = re.sub(r"\s+([。，,；;！？!?])", r"\1", s)
    s = re.sub(r"[^\s。，,；;]{0,8}[：:]\s*。", "", s)      # 「外观：。」整段删掉
    s = re.sub(r"[：:]\s*[。，,；;]", "。", s)
    s = re.sub(r"[。，,；;、]{2,}", "。", s)                # 。。 -> 。
    s = re.sub(r"^[。，,；;、\s]+", "", s)
    s = re.sub(r"[，,；;、\s]+$", "", s)
    return s.strip()


def build_desc_block(used_cards, template, desc_tpl, mode):
    """生成「第几张图是谁、长什么样、哪些能动」的设定块。

    为什么整块放最前面，而不是塞进句子里：
      1. @名字 已经在句中换成了 image 1，句子本身保持自然；
      2. 编辑类模型对开头/结尾的指令响应明显强于句中插入；
      3. 多角色时按编号成段列出，身份不容易串。

    返回 (设定块, 实际生效的 card id 集合)
    """
    mode = (mode or "core").lower()
    if mode not in DESC_MODES:
        mode = "core"
    if mode == "off" or not used_cards:
        return "", set()

    tpl = _clean_text(desc_tpl) or DEFAULT_DESC_TPL
    lines, applied = [], set()

    for n, card in enumerate(used_cards, start=1):
        if card.get("descOn") is False:
            continue

        identity = _clean_text(card.get("identity"))
        variable = _clean_text(card.get("variable"))
        detail = _clean_text(card.get("detail")) if mode == "full" else ""
        if not (identity or variable or detail):
            continue

        line = _fmt(
            tpl,
            ref=_fmt(template or "image {n}", n=n, i=n - 1),
            name=_clean_text(card.get("name")) or f"角色{n}",
            n=n, i=n - 1,
            identity=identity,
            variable=variable,
            detail=detail,
        )
        # 模板里没留 {detail} 位置，就把长文本接在句尾
        if detail and "{detail}" not in tpl:
            line = f"{line} {detail}"

        line = _tidy(line)
        if line:
            lines.append(line)
            applied.add(card.get("id"))

    if not lines:
        return "", set()

    block = "\n".join(lines)
    if len(lines) >= 2:
        block = f"{block}\n{MULTI_HINT}"
    return block, applied


def build_scene_block(scene_tags: list[str], char_tags: list[str]) -> str:
    """生成「前几张图定场景和姿势，后面的角色图顶掉里面的人」这段通用说明。

    scene_tags / char_tags 传的是已经展开好的引用标记（image 1 / image 2 …）。

    三条不变量，都是 1.5.5 逐张对比试出来的，别改回去：
      1. 只用正向写法（「把 image 2 的角色画在第一个人的位置」）。
         否定句（「不要出现原图的人」）模型基本无视。
      2. 服装/发型/脸只认角色卡，否则女孩会沿用照片里的黄裙和蓝书包。
      3. **不写任何具体外观、性别、姿势细节**。这段是通用模板：
         换一张照片、换一组卡都不用动它 —— 这正是 1.5.5 留下的坑。
         谁长什么样由卡片自己的「身份锚定」负责（desc 设定块），这里不重复。
    """
    if not scene_tags:
        return ""

    scene = scene_tags[0]
    scenes = " and ".join(scene_tags)
    char_range = ""
    if len(char_tags) > 1:
        char_range = f"{char_tags[0]} to {char_tags[-1]}"
    elif char_tags:
        char_range = char_tags[0]

    lines = [
        f"{scenes} {'is' if len(scene_tags) == 1 else 'are'} the scene and pose reference. "
        f"Rebuild the same background, environment, props, camera angle, framing and "
        f"lighting as {scene}."
    ]

    for idx, tag in enumerate(char_tags):
        ordinal = (
            SCENE_ORDINALS[idx] if idx < len(SCENE_ORDINALS) else f"number {idx + 1}"
        )
        lines.append(
            f"Draw the character from {tag} exactly where the {ordinal} person in {scene} "
            f"stands (count people from left to right): same position, same size, "
            f"same pose, same facing direction."
        )

    if char_tags:
        one = len(char_tags) == 1
        lines.append(
            f"The {'character' if one else 'characters'} from {char_range} "
            f"{'REPLACES that person' if one else 'REPLACE those people'} completely; "
            f"the people of {scene} must not appear. "
            f"Hair, faces, skin, clothing and accessories come ONLY from the character "
            f"references ({char_range}), never from {scene}."
        )
        lines.append(
            f"Exactly {'one person' if one else f'{len(char_tags)} people'} in the final "
            f"picture. Photorealistic photograph, same lighting as {scene}."
        )

    return "\n".join(lines)


# --------------------------------------------------------------------------
# @ 解析
# --------------------------------------------------------------------------

def _tag(template: str, n: int) -> str:
    """把 {n}/{i} 展开成这张图的引用标记。模板写歪了也不能让节点崩。"""
    tpl = template or "image {n}"
    try:
        return tpl.format(n=n, i=n - 1)
    except Exception:
        return f"image {n}"


def resolve_prompt(prompt: str, cards: list[dict], template: str, priority=None):
    """把 prompt 里的 @卡名 换成模型能看懂的引用标记。

    返回 (新 prompt, 引用顺序的 card 列表, 未匹配到的 @名字列表)

    ``priority`` 是个判定函数。给了它（场景参考模式），返回的引用列表会把命中的卡
    整体提到最前面，编号也跟着从 image 1 开始 —— 场景图永远是图 1，跟 @ 写在第几个无关。
    为什么允许这么调：用户脑子里就是「照片定构图，@ 的角色往上顶」，
    再要求他把 @参考1 写在句首只会多一个出错点（1.5.5 的固定说明就是这么来的）。
    """
    prompt = prompt or ""
    cards = [c for c in cards if c.get("name")]

    # 名字长的先匹配，避免「阿离」吃掉「阿离的姐姐」
    ordered_by_len = sorted(cards, key=lambda c: len(c["name"]), reverse=True)

    slots: list[dict] = []
    for card in ordered_by_len:
        token = "@" + card["name"]
        if token not in prompt:
            continue
        idx = len(slots)
        slots.append(card)
        prompt = prompt.replace(token, PLACEHOLDER.format(idx))

    # 按占位符在句子中首次出现的位置决定最终编号
    order: list[int] = []
    for m in PLACEHOLDER_RE.finditer(prompt):
        idx = int(m.group(1))
        if idx not in order:
            order.append(idx)

    if priority is not None:
        front = [i for i in order if priority(slots[i])]
        rest = [i for i in order if not priority(slots[i])]
        order = front + rest

    final_of: dict[int, int] = {slot_idx: n for n, slot_idx in enumerate(order, start=1)}

    def _to_tag(m: re.Match) -> str:
        slot_idx = int(m.group(1))
        n = final_of.get(slot_idx)
        if n is None:                      # 理论上不会发生
            return m.group(0)
        return _tag(template, n)

    new_prompt = PLACEHOLDER_RE.sub(_to_tag, prompt)
    used_cards = [slots[i] for i in order]

    # 剩下的 @xxx 是台上没有的卡，提示一下但不阻断
    dangling = re.findall(r"@([^\s@,，。、;；:：]+)", new_prompt)

    return new_prompt, used_cards, dangling


def _quick_cards(quick) -> list[dict]:
    """把「快速参考图」槽包成伪卡。

    为什么不另起一套取图逻辑：@ 解析认的是「名字 → 图」，
    角色卡和临时素材在这件事上没有区别。包成同一种形状，
    编号就会自然按 @ 在句子里出现的先后排，不用写两遍。

    **文件已经不在的槽要单独标 ``missing``，不能混进 entities。**
    它一旦参与编号就会占掉一个名额，却不产生对应的图 ——
    后面所有 ``image N`` 整体前移，提示词里写好的「image 2 是那个人」
    会指到别人身上（实测：构图图失效时，整张图变成卡里那个怪物）。
    """
    out: list[dict] = []
    for n, item in enumerate(quick or [], start=1):
        if not isinstance(item, dict):
            continue
        rel = (item.get("file") or "").strip()
        if not rel:
            continue
        out.append({
            "id": f"_q{n}",
            "name": _clean_text(item.get("name")) or f"参考{n}",
            "quick": True,
            "quickFile": rel,
            # 临时图没有身份设定，设定块里要跳过它
            "descOn": False,
            # 文件不在了：不参与编号，只在提示里报出来
            "missing": storage.abs_asset(rel) is None,
        })
    return out


def _dedupe_quick_names(entities: list[dict]) -> None:
    """名字是 @ 的唯一钥匙，重了会把两张图指成一张。只让临时图让路，不动卡名。"""
    seen = {(e.get("name") or "").strip() for e in entities if not e.get("quick")}
    for e in entities:
        if not e.get("quick"):
            continue
        name = (e.get("name") or "").strip()
        base, n = name, 1
        while name in seen:
            n += 1
            name = f"{base}_{n}"
        seen.add(name)
        e["name"] = name


# --------------------------------------------------------------------------
# 图片
# --------------------------------------------------------------------------

def _load_array(path):
    from PIL import Image, ImageOps

    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im).convert("RGB")
        return np.array(im)


def _limit_pixels(arr: np.ndarray, max_mp: float) -> np.ndarray:
    from PIL import Image

    if not max_mp or max_mp <= 0:
        return arr
    h, w = arr.shape[:2]
    budget = max_mp * 1024 * 1024
    if w * h <= budget:
        return arr
    scale = (budget / (w * h)) ** 0.5
    nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
    return np.array(Image.fromarray(arr).resize((nw, nh), Image.LANCZOS))


def _pad_to(arr: np.ndarray, width: int, height: int, fill=0.5) -> np.ndarray:
    """等比缩放后居中放进统一画布，空隙填中性灰。"""
    from PIL import Image

    h, w = arr.shape[:2]
    if w == width and h == height:
        return arr
    scale = min(width / w, height / h)
    nw, nh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    resized = np.array(Image.fromarray(arr).resize((nw, nh), Image.LANCZOS))
    canvas = np.full((height, width, 3), int(fill * 255), dtype=np.uint8)
    y0, x0 = (height - nh) // 2, (width - nw) // 2
    canvas[y0:y0 + nh, x0:x0 + nw] = resized
    return canvas


def build_image_batch(paths: list, max_mp: float):
    """把若干张参考图拼成一个 IMAGE batch（等比缩放后居中补灰）。"""
    arrays = []
    for p in paths:
        try:
            arrays.append(_limit_pixels(_load_array(p), max_mp))
        except Exception as exc:
            print(f"[怪兽牌组] 读图失败 {p}: {exc}")

    if not arrays:
        return BLANK_IMAGE.clone()

    tw = max(a.shape[1] for a in arrays)
    th = max(a.shape[0] for a in arrays)
    framed = [_pad_to(a, tw, th) for a in arrays]

    stacked = np.stack(framed, axis=0).astype(np.float32) / 255.0
    return torch.from_numpy(stacked)


def build_slot_image(path: str, max_mp: float):
    """单张参考图，原样返回（不 pad、不补灰）。

    为什么不能用上面那个 batch 拿去拆：batch 会被 pad 成统一画布、空隙填灰，
    而视频模型是**每路一张**收参考图的（MiniMax H3 的 ref_image_N 只读 batch 第一张），
    灰边会直接进模型。所以多路输出这条路必须走单图、保持原始比例。
    """
    arr = _limit_pixels(_load_array(path), max_mp)
    return torch.from_numpy(arr.astype(np.float32) / 255.0).unsqueeze(0)


# --------------------------------------------------------------------------
# 节点
# --------------------------------------------------------------------------

class CharacterWorkbench:
    """怪兽牌组 · SummonDeck 的主节点。

    类名保留 CharacterWorkbench：它就是节点类型名，改了两件事会一起坏 ——
    已存工作流找不到节点、前端 cw-workbench.js 的 beforeRegisterNodeDef 匹配不上。
    """

    CATEGORY = "怪兽牌组"
    FUNCTION = "run"
    RETURN_TYPES = ("IMAGE", "STRING", "STRING", "INT", "STRING") + ("IMAGE",) * REF_SLOTS
    RETURN_NAMES = ("参考图", "提示词", "引用对照", "张数", "原始提示词") + tuple(
        f"参考图{n}" for n in range(1, REF_SLOTS + 1)
    )
    OUTPUT_TOOLTIPS = (
        "按 prompt 中 @ 的先后顺序排列的参考图 batch（角色卡 + 快速参考图混排编号）。"
        "开了场景参考时，场景图固定排最前。"
        "给「一次吃一批图」的模型用（Qwen-Image 编辑、IPAdapter 之类）",
        "场景说明（可选）+ 角色设定块 + 已把 @卡名 替换成引用标记的提示词。"
        "直接接到采样节点的 prompt 上，不用再另外拼固定说明",
        "第几张图对应哪张卡、带设定送出了几张，核对用",
        "本次实际送出的参考图张数",
        "角色设定块 + 你写的原文。不做 @ 替换、不自动加 image 编号，给 Qwen2.1 参考出图、Character Sheet 这类固定触发句的工作流用",
    ) + tuple(
        f"第 {n} 张参考图（原比例，不补灰）。接视频模型的 ref_image_{n - 1} 这类「一路一张」的输入"
        for n in range(1, REF_SLOTS + 1)
    )
    DESCRIPTION = (
        "选卡上台，用 @卡名 引用。也可以把外面临时拿来的图拖/粘进「快速参考图」，"
        "同样用 @参考N 引用 —— 这些图不进卡库，用完即扔。"
        "打开「场景/姿势参考」后，快速参考图只提供构图和姿势，@ 的角色依次顶掉照片里的人。"
        "右边「参考图1..6」是单独出口：视频模型每路只吃一张图，就一路接一张。"
    )
    OUTPUT_NODE = False

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        # 卡片图片随时可能被替换，不允许吃缓存
        return float("nan")

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                # 单行而非多行：新版前端会把多行 STRING 渲染成真实 textarea，
                # 那样即使隐藏也照样占掉 80 多像素。单行才能压到 0 高。
                "payload": ("STRING", {
                    "multiline": False,
                    "default": '{"prompt": ""}',
                    "dynamicPrompts": False,
                }),
            },
        }

    def run(self, payload: str):
        lib = storage.load_library()
        by_id = {c["id"]: c for c in lib["cards"] if c.get("id")}
        settings = lib.get("settings") or {}
        template = settings.get("refTemplate") or "image {n}"
        max_mp = float(settings.get("maxMegapixel") or 1.0)
        send_extras = bool(settings.get("sendExtras"))

        try:
            state = json.loads(payload or "{}")
        except Exception:
            state = {}

        prompt = state.get("prompt") or ""

        # 场景/姿势参考模式：第一张图不画人，只出构图和姿势，
        # @ 的角色依次顶掉照片里的人。开不开由节点上的开关决定（payload.scene）。
        scene_mode = bool(state.get("scene"))

        def _is_scene(card) -> bool:
            """哪些引用算「场景/姿势图」：临时参考图，或者分类是场景的卡。"""
            return bool(card.get("quick")) or card.get("kind") == "scene"

        # 引用标记：节点上选的那个优先于全局设置。
        # 为什么要按节点选：Qwen 编辑认 "image 1"，H3 视频只认 "<Picture 1>"，
        # 全局设置只能二选一，来回切太容易出洋相。
        tag = state.get("tag")
        if isinstance(tag, str):
            tag = tag.strip()
            if tag and ("{n}" in tag or "{i}" in tag):
                template = tag

        # 工作台是全局的，从库里读；payload 里带的话优先（兼容老工作流）
        workbench_ids = state.get("workbench") or lib.get("workbench") or []

        # 以库为准（图可能换过），库里没了的卡退回快照
        cards = []
        for item in workbench_ids:
            cid = item.get("id") if isinstance(item, dict) else item
            card = by_id.get(cid)
            if card:
                cards.append(card)
            elif isinstance(item, dict) and item.get("name"):
                cards.append(item)

        # 临时参考图和角色卡进同一个池子：@谁谁就是 image N，不分贵贱。
        # 文件已经不在的槽先摘出去 —— 留着会白占一个编号，把后面的图整体顶错位。
        quick_cards = _quick_cards(state.get("quick"))
        missing_quick = [c for c in quick_cards if c.get("missing")]
        entities = cards + [c for c in quick_cards if not c.get("missing")]
        _dedupe_quick_names(entities)

        new_prompt, used_cards, dangling = resolve_prompt(
            prompt, entities, template, _is_scene if scene_mode else None
        )

        # prompt 里一个 @ 都没有 —— 全台送上，按上台顺序编号
        if not used_cards and entities:
            used_cards = list(entities)
            if scene_mode:
                # 编号要跟 used_cards 的顺序走，场景图仍然排在最前
                used_cards = [c for c in used_cards if _is_scene(c)] + [
                    c for c in used_cards if not _is_scene(c)
                ]
            renumbered = f"{new_prompt}".strip()
            if renumbered:
                tags = " ".join(_tag(template, i) for i in range(1, len(entities) + 1))
                new_prompt = f"{tags}. {renumbered}"
            else:
                new_prompt = ", ".join(
                    _tag(template, i) for i in range(1, len(entities) + 1)
                )

        # 角色设定：告诉模型每张图是谁、长什么样、哪些能动
        desc_block, desc_applied = build_desc_block(
            used_cards,
            template,
            settings.get("descTemplate") or DEFAULT_DESC_TPL,
            settings.get("descMode") or "core",
        )

        # 场景/姿势参考的通用说明：只讲「图 1 定构图和姿势、图 2..N 的角色顶掉里面的人」，
        # 不含任何具体外观 —— 换照片、换卡都不用动它，这才是「只写一处」。
        scene_block = ""
        scene_cards, char_cards = [], []
        if scene_mode:
            scene_cards = [c for c in used_cards if _is_scene(c)]
            char_cards = [c for c in used_cards if not _is_scene(c)]
            if scene_cards:
                n_scene = len(scene_cards)
                scene_block = build_scene_block(
                    [_tag(template, i) for i in range(1, n_scene + 1)],
                    [
                        _tag(template, i)
                        for i in range(n_scene + 1, n_scene + len(char_cards) + 1)
                    ],
                )

        head = f"{new_prompt}".strip()
        new_prompt = "\n\n".join(p for p in (scene_block, desc_block, head) if p)

        # 「原始提示词」也要带设定块 —— Qwen2.1 参考出图这类工作流接的是这一路。
        # 它的「原始」指的是不替换 @、不自动补 image 编号，不是「不带任何附加信息」。
        # 场景说明不往这里放：它整段都在讲 image N 的替换关系，
        # 而这一路没有做编号替换，塞进去只会自相矛盾。
        raw_out = prompt
        if desc_block:
            head = f"{prompt}".strip()
            raw_out = f"{desc_block}\n\n{head}" if head else desc_block

        paths, mapping_lines = [], []
        for n, card in enumerate(used_cards, start=1):
            # 临时参考图：直接指文件，不经过卡目录
            if card.get("quick"):
                p = storage.abs_asset(card.get("quickFile"))
                if p:
                    paths.append(str(p))
                    mapping_lines.append(f"{len(paths)} ← {card.get('name', '?')}（临时图）")
                else:
                    mapping_lines.append(f"— {card.get('name', '?')} 临时图已丢失")
                continue

            files = [card.get("main")] if card.get("main") else []
            if send_extras:
                files += [e.get("file") for e in (card.get("extras") or []) if e.get("file")]
            resolved = [str(storage.abs_asset(f)) for f in files if storage.abs_asset(f)]
            for p in resolved:
                paths.append(p)
                mapping_lines.append(f"{len(paths)} ← {card.get('name', '?')}")
            if not resolved:
                mapping_lines.append(f"— {card.get('name', '?')} 缺图")

        images = build_image_batch(paths, max_mp)
        count = len(paths)

        # 多路出口：一路一张、保持原比例，专门喂「每个插槽吃一张图」的模型
        slots = []
        for p in paths[:REF_SLOTS]:
            try:
                slots.append(build_slot_image(p, max_mp))
            except Exception as exc:
                print(f"[怪兽牌组] 单路读图失败 {p}: {exc}")
                slots.append(BLANK_IMAGE.clone())
        while len(slots) < REF_SLOTS:
            slots.append(BLANK_IMAGE.clone())
        if count > REF_SLOTS:
            print(
                f"[怪兽牌组] 参考图 {count} 张，超出 {REF_SLOTS} 路出口的部分只在「参考图」batch 里"
            )

        mapping = "\n".join(mapping_lines) if mapping_lines else "（没有引用任何卡）"
        if scene_mode:
            if scene_block:
                names = "、".join(c.get("name", "?") for c in scene_cards)
                span = f"image 1..{len(scene_cards)}" if len(scene_cards) > 1 else "image 1"
                mapping = (
                    f"场景/姿势参考：{names}（{span}，已自动加替换说明）\n{mapping}"
                )
            else:
                mapping = (
                    "⚠️ 开了「场景/姿势参考」，但这次没有 @ 任何快速参考图/场景卡，"
                    "所以没加替换说明。\n"
                    "拖一张照片进「快速参考图」，在提示词里 @ 它即可。\n"
                ) + mapping
                print("[怪兽牌组] 场景参考模式已开，但没有引用场景图")
        if desc_applied:
            mode_label = {"off": "关闭", "core": "身份锚定", "full": "全部设定"}.get(
                (settings.get("descMode") or "core").lower(), "身份锚定"
            )
            mapping += f"\n带设定送出：{len(desc_applied)} 张（{mode_label}）"
        if missing_quick:
            gone = "、".join(c["name"] for c in missing_quick)
            mapping += (
                f"\n\n⚠️ 这些临时参考图的文件已经不在了，已跳过（不占编号）：{gone}\n"
                "重新拖一张进来即可，名字会自动接回同一个 @，提示词不用改。"
            )
            print(f"[怪兽牌组] 临时参考图文件已失效：{gone}")
        if dangling:
            missing = "、".join(dict.fromkeys(dangling))
            mapping += f"\n\n台上没有这些名字，未替换：{missing}"
            print(f"[怪兽牌组] 未匹配的 @ 引用：{missing}")

        return (images, new_prompt, mapping, count, raw_out, *slots)


NODE_CLASS_MAPPINGS = {"CharacterWorkbench": CharacterWorkbench}
# 显示名换了，**节点类型名故意没换** —— 它是已存工作流里的标识，
# 改了会让老工作流里的节点变红，用户得重新接线。
NODE_DISPLAY_NAME_MAPPINGS = {"CharacterWorkbench": "🎴 怪兽牌组 · SummonDeck"}
