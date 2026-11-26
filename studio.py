"""怪兽牌组 · 傻瓜模式（Studio）

不开画布、不连线：选模型 → 填几个参数 → 出图 / 出片。

三条设计原则，决定了它能「一个插件全包」：

1. **不碰画布**。整张图在服务端拼成 API JSON 直接提交，不需要
   Get/Set、尺寸切换这类第三方便利节点，用户在画布上看到的是空。
   这样用户装一个插件就够，不会因为缺别人的节点而变红。
2. **只认能配上对的模型**。按 safetensors 文件头分类，配不齐就直说缺什么，
   而不是让用户去猜「这个文件该放哪个目录」。
3. **参数只暴露人话**。尺寸 / 步数 / 时长；其余用验证过的默认值。

对外接口都在 server.py 里注册，前缀 /character_workbench/studio。
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path

try:
    from . import storage
except ImportError:
    import storage  # type: ignore


# --------------------------------------------------------------------------
# 模型盘点
# --------------------------------------------------------------------------

MODEL_FOLDERS = (
    "diffusion_models", "unet", "checkpoints",
    "text_encoders", "clip", "vae", "loras",
)

# 认得的家族。第一个命中的算数，所以把具体的放前面。
FAMILY_RULES = (
    ("h3", ("minimax_h3", "minimax-h3", "h3_ref2va", "h3-fl2va", "h3_")),
    ("qwen", ("qwen", "redqw")),
    ("flux", ("flux",)),
    ("anima", ("anima",)),
    ("wan", ("wan2", "wan_", "wan-")),
    ("krea", ("krea",)),
    ("sdxl", ("sdxl", "sd_xl", "sd-xl")),
    ("sd15", ("v1-5", "sd15", "sd1.5", "chilloutmix", "abyssorange", "anything")),
)

# 这些家族能进傻瓜模式；其余只列出来，不假装支持
IMAGE_FAMILIES = {"qwen", "flux", "sdxl", "sd15", "anima", "krea"}
VIDEO_FAMILIES = {"h3", "wan"}

_HEADER_CACHE: dict[tuple, dict | None] = {}
_SCAN = {"at": 0.0, "data": None, "building": False}
SCAN_TTL = 120.0


def _read_safetensors_header(path: Path) -> dict | None:
    """只读文件头那几十 KB。不读整份权重 —— 那是十几 GB。"""
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), st.st_mtime_ns, st.st_size)
    if key in _HEADER_CACHE:
        return _HEADER_CACHE[key]

    header = None
    try:
        with path.open("rb") as fh:
            raw = fh.read(8)
            if len(raw) == 8:
                size = int.from_bytes(raw, "little")
                # 头部正常在几 KB ~ 几 MB；离谱的值说明不是 safetensors
                if 2 <= size <= 64 * 1024 * 1024:
                    header = json.loads(fh.read(size).decode("utf-8", "ignore"))
    except Exception:
        header = None

    if len(_HEADER_CACHE) > 4000:
        _HEADER_CACHE.clear()
    _HEADER_CACHE[key] = header
    return header


def _kind_from_header(header: dict | None, folder: str, name: str = "") -> str:
    """safetensors 张量名 → 这是什么东西。"""
    low = (name or "").lower()
    # 音频 VAE 的层名（encoder.block.*）和文本编码器很像，靠文件名先兜一层
    if "audio_vae" in low or "audio-vae" in low:
        return "vae"
    if "vae" in low and "clip" not in low:
        return "vae"

    if not header:
        return {
            "vae": "vae", "text_encoders": "clip", "clip": "clip",
            "loras": "lora", "checkpoints": "checkpoint",
        }.get(folder, "diffusion")

    keys = [k for k in header.keys() if k != "__metadata__"]
    blob = "\x00".join(keys[:4000])

    if ".lora_A." in blob or ".lora_B." in blob or "lora_unet" in blob:
        return "lora"
    if "first_stage_model." in blob:
        return "checkpoint"          # 带 VAE 的全量 ckpt
    if ("encoder.down_blocks" in blob or "decoder.up_blocks" in blob) \
            and "model.diffusion_model" not in blob:
        return "vae"
    if ("model.layers." in blob or "text_model.encoder.layers" in blob
            or "encoder.block." in blob or "model.embed_tokens" in blob):
        return "clip"
    if ("double_blocks" in blob or "single_blocks" in blob
            or "input_blocks" in blob or "model.diffusion_model" in blob):
        return "checkpoint" if "first_stage_model." in blob else "diffusion"
    return {
        "vae": "vae", "text_encoders": "clip", "clip": "clip",
        "loras": "lora", "checkpoints": "checkpoint",
    }.get(folder, "diffusion")


def _family(name: str, header: dict | None) -> str:
    low = name.lower()
    for fam, pats in FAMILY_RULES:
        if any(p in low for p in pats):
            return fam
    # 文件名看不出来时，用张量名兜底
    if header:
        keys = "\x00".join([k for k in header.keys() if k != "__metadata__"][:2000])
        if "minimax" in keys:
            return "h3"
        if "double_blocks" in keys and "txt_mod" in keys:
            return "qwen"
        if "double_blocks" in keys and "single_blocks" in keys:
            return "flux"
    return "unknown"


def _quant(name: str, path: Path) -> str:
    low = name.lower()
    for tag, label in (
        ("gguf", "gguf"), ("q4_", "q4"), ("q5_", "q5"), ("q8_", "q8"),
        ("fp8", "fp8"), ("nvfp4", "nvfp4"), ("awq", "awq"),
        ("int8", "int8"), ("w4a8", "w4a8"), ("fp16", "fp16"),
        ("bf16", "bf16"),
    ):
        if tag in low:
            return label
    if path.suffix.lower() == ".gguf":
        return "gguf"
    return ""


def _role(kind: str, family: str) -> str:
    if kind == "lora":
        return "lora"
    if kind == "vae":
        return "vae"
    if kind == "clip":
        return "clip"
    if family in VIDEO_FAMILIES:
        return "video"
    if family in IMAGE_FAMILIES:
        return "image"
    return "other"


def _list_model_files():
    import folder_paths  # type: ignore

    seen = set()
    out = []
    for folder in MODEL_FOLDERS:
        try:
            names = folder_paths.get_filename_list(folder)
        except Exception:
            continue
        for name in names:
            try:
                full = folder_paths.get_full_path(folder, name)
            except Exception:
                full = None
            if not full:
                continue
            p = Path(full)
            if p.suffix.lower() not in (".safetensors", ".ckpt", ".pt", ".pth", ".gguf"):
                continue
            key = str(p).lower()
            if key in seen:
                continue
            seen.add(key)
            try:
                size = p.stat().st_size
            except OSError:
                continue
            if size < 32 * 1024 * 1024:      # 32MB 以下基本不是模型
                continue
            out.append((name, p, folder, size))
    return out


def scan_models(force: bool = False) -> dict:
    """盘一遍所有模型目录，按「能干什么」归类。结果缓存 2 分钟。"""
    now = time.time()
    if not force and _SCAN["data"] and now - _SCAN["at"] < SCAN_TTL:
        return _SCAN["data"]

    items = []
    for name, path, folder, size in _list_model_files():
        header = _read_safetensors_header(path) if path.suffix.lower() == ".safetensors" else None
        kind = _kind_from_header(header, folder, name)
        fam = _family(name, header)
        items.append({
            "name": name,
            "path": str(path),
            "folder": folder,
            "kind": kind,
            "family": fam,
            "role": _role(kind, fam),
            "quant": _quant(name, path),
            "sizeGB": round(size / (1024 ** 3), 2),
            "supported": fam in IMAGE_FAMILIES or fam in VIDEO_FAMILIES,
        })

    items.sort(key=lambda m: (m["role"], -m["sizeGB"]))
    data = {
        "models": items,
        "counts": {
            "image": sum(1 for m in items if m["role"] == "image"),
            "video": sum(1 for m in items if m["role"] == "video"),
            "clip": sum(1 for m in items if m["role"] == "clip"),
            "vae": sum(1 for m in items if m["role"] == "vae"),
            "lora": sum(1 for m in items if m["role"] == "lora"),
        },
        "scannedAt": int(now * 1000),
    }
    _SCAN.update({"at": now, "data": data})
    return data


# --------------------------------------------------------------------------
# 配方（recipe）
# --------------------------------------------------------------------------
# 一条配方 = 一个能力：需要哪几类模型、暴露哪几个参数、怎么拼图。

RECIPES = [
    {
        "id": "qwen_image",
        "label": "Qwen 图片",
        "desc": "写一句就出图；扔一张参考图进去就是改图",
        "kind": "image",
        "family": "qwen",
        "ref": "optional",
        # 只给比例：点了比例就按当前宽度换算另一边；锁比例时改一边另一边自动跟
        "ratios": [[1, 1], [4, 3], [3, 2], [16, 10], [16, 9], [9, 16], [2, 3], [3, 4]],
        "defaultRatio": [16, 10],
        "defaultSize": [1024, 640],
        "steps": {"min": 4, "max": 40, "default": 12},
        "batch": {"min": 1, "max": 4, "default": 1},
        "cfg": 1.0,
    },
    {
        "id": "h3_video",
        "label": "H3 视频分镜",
        "desc": "一段接一段，下一段自动用上一段最后一帧；同一段可以分叉试不同走向",
        "kind": "video",
        "family": "h3",
        "ref": "required",
        "ratios": [[16, 9], [9, 16], [1, 1], [4, 3], [3, 4]],
        "defaultRatio": [16, 9],
        "defaultSize": [448, 256],
        "resolutions": [240, 320, 480],
        "defaultRes": 240,
        "seconds": {"min": 1, "max": 15, "default": 5},
        "steps": {"min": 2, "max": 20, "default": 6},
        "fps": 24,
    },
]

_CLIP_HINTS = {
    "qwen": ("qwen3vl_8b", "qwen3vl", "qwenimage21"),
    "h3": ("qwen3vl_32b", "minimax", "qwen3vl"),
    "flux": ("qwen_3_8b", "qwen3vl", "t5"),
    "sdxl": ("clip_l", "clip_g", "t5"),
    "sd15": ("clip_l", "clip_g", "t5"),
}
_VAE_HINTS = {
    "qwen": ("qwen_image_2.1_vae", "qwen_image_vae", "qwen"),
    "h3": ("minimax_h3_video_vae", "minimax", "h3"),
    "flux": ("flux2", "flux"),
}
_UNET_HINTS = {
    "qwen": ("redqw21", "redqw", "qwen-image-2.1", "qwen"),
    "h3": ("minimax_h3_ref2va", "minimax_h3", "h3"),
    "flux": ("flux-2", "flux2", "flux"),
}


def _pick(models: list[dict], role: str, family: str, hints) -> dict | None:
    cands = [m for m in models if m["role"] == role and m["family"] == family]
    if not cands:
        return None

    def score(m):
        low = m["name"].lower()
        for i, h in enumerate(hints):
            if h in low:
                return i
        return len(hints) + 1

    cands.sort(key=lambda m: (score(m), -m["sizeGB"]))
    return cands[0]


def analyze_recipe(recipe: dict, scan: dict) -> dict:
    """这条配方当前能不能跑：配上对的模型 + 缺什么。"""
    models = scan["models"]
    fam = recipe["family"]
    out = dict(recipe)
    out["picks"] = {}
    missing = []

    if recipe["kind"] == "image":
        unet = _pick(models, "image", fam, _UNET_HINTS.get(fam, ()))
        clip = _pick(models, "clip", fam, _CLIP_HINTS.get(fam, ()))
        vae = _pick(models, "vae", fam, _VAE_HINTS.get(fam, ()))
        if not unet:
            missing.append(f"主模型（{fam} 家族）")
        if not clip:
            missing.append("文本编码器 CLIP")
        if not vae:
            missing.append("VAE")
        out["picks"] = {
            "unet": unet["name"] if unet else "",
            "clip": clip["name"] if clip else "",
            "vae": vae["name"] if vae else "",
        }
    else:
        unet = _pick(models, "video", fam, _UNET_HINTS.get(fam, ()))
        clip = _pick(models, "clip", fam, _CLIP_HINTS.get(fam, ()))
        # 视频要两套 VAE：画面 VAE + 音频 VAE，名字里能分出来
        vaes = [m for m in models if m["role"] == "vae" and m["family"] == fam]
        vae = next((m for m in vaes if "audio" not in m["name"].lower()), None)
        audio = next((m for m in vaes if "audio" in m["name"].lower()), None)
        lora = _pick(models, "lora", fam, ("h3_turbo", "turbo"))
        if not unet:
            missing.append(f"视频主模型（{fam} 家族）")
        if not clip:
            missing.append("文本编码器")
        if not vae:
            missing.append("视频 VAE")
        if not audio:
            missing.append("音频 VAE")
        out["picks"] = {
            "unet": unet["name"] if unet else "",
            "clip": clip["name"] if clip else "",
            "vae": vae["name"] if vae else "",
            "audio_vae": audio["name"] if audio else "",
            "lora": lora["name"] if lora else "",
        }

    out["missing"] = missing
    out["available"] = not missing
    return out


def list_recipes(scan: dict | None = None) -> list[dict]:
    scan = scan or scan_models()
    return [analyze_recipe(r, scan) for r in RECIPES]


# --------------------------------------------------------------------------
# 拼图
# --------------------------------------------------------------------------

def _qwen_graph(*, unet, clip, vae, prompt, negative, width, height,
                steps, cfg, seed, batch, refs, loras=None, prefix) -> dict:
    """Qwen 图片：0 张参考=文生图；1~3 张=编辑（支持角色卡 @ 多角色）。"""
    refs = [r for r in (refs or []) if r][:3]
    loras = (loras or [])[:3]
    g = {
        "1": {"class_type": "UNETLoader",
              "inputs": {"unet_name": unet, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": clip, "type": "qwen_image", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
        "4": {"class_type": "QwenImage21Cache",
              "inputs": {"device": "auto", "dtype": "default", "model": ["1", 0]}},
        "5": {"class_type": "EmptyLatentImage",
              "inputs": {"width": int(width), "height": int(height),
                         "batch_size": int(batch)}},
        "6": {"class_type": "KSampler",
              "inputs": {
                  "seed": int(seed), "steps": int(steps), "cfg": float(cfg),
                  "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0,
                  "model": ["4", 0],
                  "latent_image": ["5", 0],
              }},
        "7": {"class_type": "VAEDecode",
              "inputs": {"samples": ["6", 0], "vae": ["3", 0]}},
        "8": {"class_type": "SaveImage",
              "inputs": {"filename_prefix": prefix, "images": ["7", 0]}},
    }

    # 用户挂的 LoRA：串在 UNET 和 QwenImage21Cache 之间，最多 3 个
    model_ref = ["1", 0]
    for i, item in enumerate(loras):
        node_id = str(60 + i)
        g[node_id] = {"class_type": "LoraLoaderModelOnly",
                      "inputs": {"lora_name": item["name"],
                                 "strength_model": float(item.get("strength", 0.8)),
                                 "model": model_ref}}
        model_ref = [node_id, 0]
    g["4"]["inputs"]["model"] = model_ref

    if refs:
        enc_inputs = {"clip": ["2", 0], "prompt": prompt, "vae": ["3", 0]}
        for i, name in enumerate(refs, start=1):
            g[f"1{i}"] = {"class_type": "LoadImage", "inputs": {"image": name}}
            # 每张参考图先压到 1024：Qwen 编辑按图编码 token，原图越大越慢
            g[f"2{i}"] = {"class_type": "ImageScaleToMaxDimension",
                          "inputs": {"image": [f"1{i}", 0], "upscale_method": "lanczos",
                                     "largest_size": 1024}}
            enc_inputs[f"image{i}"] = [f"2{i}", 0]
        g["31"] = {"class_type": "TextEncodeQwenImageEditPlus", "inputs": enc_inputs}
        g["32"] = {"class_type": "TextEncodeQwenImageEditPlus",
                   "inputs": {"clip": ["2", 0], "prompt": negative or ""}}
        g["6"]["inputs"]["positive"] = ["31", 0]
        g["6"]["inputs"]["negative"] = ["32", 0]
    else:
        g["11"] = {"class_type": "TextEncodeQwenImage21",
                   "inputs": {"clip": ["2", 0], "prompt": prompt,
                              "negative_prompt": negative or "",
                              "resolution": 1024}}
        g["6"]["inputs"]["positive"] = ["11", 0]
        g["6"]["inputs"]["negative"] = ["11", 1]

    return g


def _h3_graph(*, unet, clip, vae, audio_vae, lora, prompt, width, height,
              length, steps, seed, refs=None, loras=None, guide_name="",
              prefix="studio/h3") -> dict:
    """MiniMax H3 参考图 → 视频。

    两件事分开，别混：
      - ``refs``：**角色参考**（@ 的卡），最多 4 路，对应 ref_image_0..3；
      - ``guide_name``：**起手帧**，用 AddGuide 钉在第 0 帧 —— 接力时放上一段的最后一帧，
        第一段放素材图。只当参考图不钉帧的话，模型会重新构图。

    ``lora`` 是自动带上的加速 LoRA；``loras`` 是用户在工作室里额外挂的，
    依次串成 LoraLoaderModelOnly 链。
    """
    base_model = ["1", 0]
    g = {
        "1": {"class_type": "UNETLoader",
              "inputs": {"unet_name": unet, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader",
              "inputs": {"clip_name": clip, "type": "minimax", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": vae}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": audio_vae}},
        "6": {"class_type": "MiniMaxH3ReferenceToVideo",
              "inputs": {
                  "clip": ["2", 0], "vae": ["3", 0], "audio_vae": ["4", 0],
                  "prompt": prompt,
                  "width": int(width), "height": int(height),
                  "length": int(length), "ref_image_size": "match",
              }},
        "7": {"class_type": "RandomNoise", "inputs": {"noise_seed": int(seed)}},
        "8": {"class_type": "BasicScheduler",
              "inputs": {"scheduler": "simple", "steps": int(steps),
                         "denoise": 1.0, "model": base_model}},
        "9": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "res_multistep"}},
        "10": {"class_type": "BasicGuider",
               "inputs": {"model": base_model, "conditioning": ["6", 0]}},
        "11": {"class_type": "SamplerCustomAdvanced",
               "inputs": {"noise": ["7", 0], "guider": ["10", 0],
                          "sampler": ["9", 0], "sigmas": ["8", 0],
                          "latent_image": ["6", 1]}},
        "12": {"class_type": "VAEDecode",
               "inputs": {"samples": ["11", 0], "vae": ["3", 0]}},
        "13": {"class_type": "VAEDecodeAudio",
               "inputs": {"samples": ["11", 0], "vae": ["4", 0]}},
        "14": {"class_type": "CreateVideo",
               "inputs": {"fps": 24, "bit_depth": 8, "color_space": "sRGB",
                          "chroma_subsampling": "none", "codec": "none",
                          "images": ["12", 0], "audio": ["13", 0]}},
        "15": {"class_type": "SaveVideo",
               "inputs": {"filename_prefix": prefix,
                          "format": "auto", "format.codec": "h264",
                          "format.codec.encoding": "auto", "codec": "auto",
                          "video": ["14", 0]}},
    }

    # LoRA 链：加速 LoRA 在前，用户挂的依次串上
    chain = []
    if lora:
        chain.append({"name": lora, "strength": 1.0})
    chain += [x for x in (loras or []) if x.get("name")]
    chain = chain[:4]
    model_ref = ["1", 0]
    for i, item in enumerate(chain):
        node_id = str(18 + i)
        g[node_id] = {"class_type": "LoraLoaderModelOnly",
                      "inputs": {"lora_name": item["name"],
                                 "strength_model": float(item.get("strength", 1.0)),
                                 "model": model_ref}}
        model_ref = [node_id, 0]
    if chain:
        g["8"]["inputs"]["model"] = model_ref
        g["10"]["inputs"]["model"] = model_ref

    refs = [r for r in (refs or []) if r][:4]
    for i, name in enumerate(refs):
        node_id = f"4{i}"
        g[node_id] = {"class_type": "LoadImage", "inputs": {"image": name}}
        g["6"]["inputs"][f"ref_images.ref_image_{i}"] = [node_id, 0]

    if guide_name:
        # 起手帧单独一路：接上一段的尾帧，或第一段的素材图
        g["5"] = {"class_type": "LoadImage", "inputs": {"image": guide_name}}
        g["16"] = {"class_type": "MiniMaxH3AddGuide",
                   "inputs": {"positive": ["6", 0], "latent": ["6", 1],
                              "frame_idx": 0,
                              "vae": ["3", 0], "audio_vae": ["4", 0],
                              "image": ["5", 0]}}
        g["10"]["inputs"]["conditioning"] = ["16", 0]

    return g


def _compose_cards(prompt: str, workbench_ids: list[str], template: str | None = None):
    """工作室的「工作台 + @」：和画布节点同一套规则。

    - @ 出现的先后 = 参考图编号；
    - 角色卡的「身份锚定」自动拼成设定块放在最前；
    - 一个 @ 都没有时按工作台顺序全送（和节点一致）。
    """
    if not workbench_ids:
        return [], prompt, []
    lib = storage.load_library()
    by_id = {c["id"]: c for c in lib.get("cards", []) if c.get("id")}
    cards = [by_id[i] for i in workbench_ids if i in by_id]
    if not cards:
        return [], prompt, []

    try:
        from . import nodes as N
    except ImportError:
        import nodes as N  # type: ignore

    settings = lib.get("settings") or {}
    template = template or settings.get("refTemplate") or "image {n}"
    resolved, used, _dangling = N.resolve_prompt(prompt, cards, template)
    if not used:
        used = list(cards)
    desc, _applied = N.build_desc_block(
        used, template,
        settings.get("descTemplate") or N.DEFAULT_DESC_TPL,
        settings.get("descMode") or "core",
    )
    final = "\n\n".join(p for p in (desc, resolved.strip()) if p)

    refs, names = [], []
    for card in used[:4]:          # H3 四路；Qwen 只用前 3 路
        try:
            refs.append(stage_card_main(card["id"]))
            names.append(card.get("name") or "?")
        except Exception as exc:
            print(f"[怪兽牌组] 卡片参考图入队失败 {card.get('name')}: {exc}")
    return refs, final, names


def build_graph(recipe: dict, params: dict, picks: dict) -> dict:
    rid = recipe["id"]
    if rid == "qwen_image":
        return _qwen_graph(
            unet=picks["unet"], clip=picks["clip"], vae=picks["vae"],
            prompt=params["prompt"], negative=params.get("negative", ""),
            width=params["width"], height=params["height"],
            steps=params["steps"], cfg=recipe.get("cfg", 1.0),
            seed=params["seed"], batch=params.get("batch", 1),
            refs=params.get("refs") or [],
            loras=params.get("loras") or [],
            prefix="studio/qwen",
        )
    if rid == "h3_video":
        return _h3_graph(
            unet=picks["unet"], clip=picks["clip"], vae=picks["vae"],
            audio_vae=picks["audio_vae"], lora=picks.get("lora") or "",
            prompt=params["prompt"],
            width=params["width"], height=params["height"],
            length=params["length"], steps=params["steps"],
            seed=params["seed"],
            refs=params.get("refs") or [],
            loras=params.get("loras") or [],
            guide_name=params.get("guide") or "",
            prefix="studio/h3",
        )
    raise ValueError(f"不认识的配方：{rid}")


# --------------------------------------------------------------------------
# 任务
# --------------------------------------------------------------------------

JOBS: dict[str, dict] = {}
MAX_JOBS = 30


def _now() -> int:
    return int(time.time() * 1000)


def _server():
    from server import PromptServer  # type: ignore
    return PromptServer.instance


def _input_dir() -> Path:
    import folder_paths  # type: ignore
    return Path(folder_paths.get_input_directory())


def _output_dir() -> Path:
    import folder_paths  # type: ignore
    return Path(folder_paths.get_output_directory())


def _prune():
    if len(JOBS) <= MAX_JOBS:
        return
    done = [j for j in JOBS.values() if j["status"] in ("done", "failed", "cancelled")]
    done.sort(key=lambda j: j["createdAt"])
    for j in done[: len(JOBS) - MAX_JOBS]:
        JOBS.pop(j["id"], None)


async def _post_prompt(graph: dict, client_id: str) -> str:
    import aiohttp

    port = getattr(_server(), "port", 8188)
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"http://127.0.0.1:{port}/prompt",
            json={"prompt": graph, "client_id": client_id},
            timeout=aiohttp.ClientTimeout(total=30),
        ) as r:
            text = await r.text()
            if r.status != 200:
                raise RuntimeError(f"提交失败 HTTP {r.status}: {text[:300]}")
            data = json.loads(text)
    pid = data.get("prompt_id")
    if not pid:
        raise RuntimeError(f"没拿到 prompt_id：{text[:200]}")
    return pid


async def _wait(prompt_id: str, job: dict, timeout: float = 1800.0) -> dict:
    import aiohttp

    port = getattr(_server(), "port", 8188)
    base = f"http://127.0.0.1:{port}"
    started = time.time()
    async with aiohttp.ClientSession() as session:
        while True:
            if job.get("cancelled"):
                raise RuntimeError("已取消")
            if time.time() - started > timeout:
                raise TimeoutError("等结果超时")

            try:
                async with session.get(f"{base}/history/{prompt_id}",
                                       timeout=aiohttp.ClientTimeout(total=10)) as r:
                    hist = await r.json()
            except Exception:
                hist = {}

            if prompt_id in hist:
                entry = hist[prompt_id]
                status = entry.get("status") or {}
                if status.get("status_str") == "error":
                    raise RuntimeError("执行报错：" + json.dumps(
                        status.get("messages") or [], ensure_ascii=False)[:300])
                return entry

            job["elapsed"] = round(time.time() - job["startedAt"], 1)
            await asyncio.sleep(1.0)


def _images_of(entry: dict) -> list[dict]:
    out = []
    for _node, node_out in (entry.get("outputs") or {}).items():
        for img in (node_out.get("images") or []):
            if img.get("type") != "temp":
                out.append({k: img.get(k) for k in ("filename", "subfolder", "type")})
    return out


async def _run(job: dict, graph: dict):
    try:
        job.update({"status": "running", "stage": "提交中", "startedAt": time.time()})
        pid = await _post_prompt(graph, f"studio-{job['id']}")
        job["promptId"] = pid
        job["stage"] = "生成中"
        entry = await _wait(pid, job)
        job["images"] = _images_of(entry)
        job["status"] = "done"
        job["stage"] = "完成"
        job["elapsed"] = round(time.time() - job["startedAt"], 1)
    except Exception as exc:
        job["status"] = "cancelled" if job.get("cancelled") else "failed"
        job["stage"] = "已取消" if job.get("cancelled") else "失败"
        job["error"] = str(exc)
        job["elapsed"] = round(time.time() - job.get("startedAt", time.time()), 1)


def start_job(recipe: dict, params: dict, picks: dict) -> dict:
    job = {
        "id": "s_" + uuid.uuid4().hex[:10],
        "recipe": recipe["id"],
        "status": "queued",
        "stage": "排队",
        "createdAt": _now(),
        "createdAtMs": _now(),
        "params": {k: v for k, v in params.items() if k != "prompt"},
        "prompt": params.get("prompt", ""),
        "images": [],
        "elapsed": 0,
    }
    graph = build_graph(recipe, params, picks)
    try:
        job["_task"] = asyncio.get_running_loop().create_task(_run(job, graph))
    except RuntimeError:
        job.update({"status": "failed", "error": "没有事件循环"})
    JOBS[job["id"]] = job
    _prune()
    return snapshot(job["id"])


def snapshot(job_id: str) -> dict | None:
    job = JOBS.get(job_id)
    if not job:
        return None
    out = {k: v for k, v in job.items() if not k.startswith("_")}
    if job["status"] in ("queued", "running") and job.get("startedAt"):
        out["elapsed"] = round(time.time() - job["startedAt"], 1)
    return out


def cancel(job_id: str) -> bool:
    job = JOBS.get(job_id)
    if not job:
        return False
    job["cancelled"] = True
    if job["status"] in ("queued", "running"):
        job["status"] = "cancelled"
        job["stage"] = "已取消"
    return True


# --------------------------------------------------------------------------
# 输入图 / 存成卡
# --------------------------------------------------------------------------

def stage_input_file(data: bytes, suffix: str) -> str:
    """把用户选的参考图放进 ComfyUI input 目录，返回文件名。"""
    import hashlib

    suffix = suffix if suffix and suffix.startswith(".") else ".png"
    name = f"studio_{hashlib.sha1(data).hexdigest()[:12]}{suffix.lower()}"
    dst = _input_dir() / name
    if not dst.exists():
        dst.write_bytes(data)
    return name


def save_to_card(job_id: str, name: str) -> dict:
    job = JOBS.get(job_id)
    if not job or job["status"] != "done" or not job.get("images"):
        raise ValueError("这个任务还没有结果")
    img = job["images"][0]
    src = _output_dir() / (img.get("subfolder") or "") / img["filename"]
    if not src.is_file():
        raise ValueError("结果文件不见了")

    card = storage.create_card({"name": (name or "工作室作品").strip()})
    folder = storage.card_dir(card["id"])
    main_path = folder / "main.png"
    thumb_path = folder / "thumb.jpg"

    from PIL import Image

    with Image.open(src) as im:
        im.convert("RGB").save(main_path, "PNG", optimize=True)
    if not storage.make_thumb(main_path, thumb_path):
        thumb_path, thumb_name = main_path, "main.png"
    else:
        thumb_name = "thumb.jpg"

    card = storage.update_card(card["id"], {
        "main": f"{card['id']}/main.png",
        "thumb": f"{card['id']}/{thumb_name}",
        "coverSource": "ai",
    })
    return card or {}


def create_card_from_input(name: str, input_file: str, category_id: str = "") -> dict:
    """工作室里「新建角色」：拿一张刚上传的图当底稿，建一张正式卡。"""
    src = (_input_dir() / (input_file or "")).resolve()
    try:
        src.relative_to(_input_dir().resolve())
    except Exception:
        raise ValueError("路径越界")
    if not src.is_file():
        raise ValueError("找不到这张图")

    if not category_id:
        lib = storage.load_library()
        category_id = (lib.get("categories") or [{}])[0].get("id", "")
    card = storage.create_card({"name": (name or "新角色").strip(), "categoryId": category_id})
    folder = storage.card_dir(card["id"])
    main_path = folder / "main.png"

    from PIL import Image

    with Image.open(src) as im:
        im.convert("RGB").save(main_path, "PNG", optimize=True)
    thumb_path = folder / "thumb.jpg"
    thumb_name = "thumb.jpg" if storage.make_thumb(main_path, thumb_path) else "main.png"

    card = storage.update_card(card["id"], {
        "main": f"{card['id']}/main.png",
        "thumb": f"{card['id']}/{thumb_name}",
        "coverSource": "ai",
    })
    return card or {}


def stage_card_main(card_id: str) -> str:
    """把卡片的底稿塞进 input 目录，返回文件名（给工作室当参考图）。"""
    card = next((c for c in storage.load_library().get("cards", [])
                 if c.get("id") == card_id), None)
    if not card:
        raise ValueError("没有这张卡")
    src = storage.abs_asset(card.get("main") or "")
    if not src or not Path(src).is_file():
        raise ValueError("这张卡还没有底稿")
    return stage_input_file(Path(src).read_bytes(), src.suffix)


def compose_videos(items: list[dict]) -> dict:
    """按勾选顺序把几段 mp4 拼成一条。

    先用 concat + copy（H3 各段编码参数一致，秒级完成）；
    尺寸/编码不一致时退回重编码，仍失败就报人话。
    """
    import subprocess

    import imageio_ffmpeg

    if not items:
        raise ValueError("没有选中任何分段")

    out_root = _output_dir()
    paths = []
    for item in items:
        rel = (item.get("file") or item.get("filename") or "").strip().replace("\\", "/")
        sub = (item.get("subfolder") or "").strip().replace("\\", "/")
        if not rel:
            continue
        if sub and not rel.startswith(sub + "/"):
            rel = f"{sub}/{rel}"
        p = (out_root / rel).resolve()
        try:
            p.relative_to(out_root.resolve())
        except Exception:
            raise ValueError(f"路径越界：{rel}")
        if not p.is_file():
            raise ValueError(f"文件不存在：{rel}")
        paths.append(p)

    if len(paths) < 2:
        raise ValueError("至少要选两段")

    folder = out_root / "studio"
    folder.mkdir(parents=True, exist_ok=True)
    name = f"compose_{uuid.uuid4().hex[:8]}.mp4"
    out = folder / name

    list_file = folder / f"_concat_{uuid.uuid4().hex[:6]}.txt"
    list_file.write_text(
        "\n".join(f"file '{p.as_posix()}'" for p in paths), encoding="utf-8"
    )

    ff = imageio_ffmpeg.get_ffmpeg_exe()
    attempts = [
        # 各段参数一致时直接复制流，最快
        [ff, "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
         "-c", "copy", "-movflags", "+faststart", str(out)],
        # 不一致时重编码
        [ff, "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
         "-movflags", "+faststart", str(out)],
    ]

    last_error = ""
    for cmd in attempts:
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=600)
            if out.is_file() and out.stat().st_size > 0:
                break
            last_error = (res.stderr or b"").decode("utf-8", "ignore")[-300:]
        except Exception as exc:
            last_error = str(exc)
    try:
        list_file.unlink()
    except OSError:
        pass

    if not out.is_file() or out.stat().st_size <= 0:
        raise ValueError(
            "合成失败：分段尺寸/编码不一致时也会失败。"
            + (f"（{last_error}）" if last_error else "")
        )

    return {
        "file": name,
        "subfolder": "studio",
        "url": f"/view?filename={name}&subfolder=studio&type=output",
        "sizeMB": round(out.stat().st_size / 1024 / 1024, 2),
    }


def _last_frame(video_path: Path) -> Path | None:
    """抽视频最后一帧，写进 input 目录，给下一段当参考图。"""
    try:
        import cv2  # noqa: F401

        cap = cv2.VideoCapture(str(video_path))
        count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        ok, frame = False, None
        for idx in (count - 1, count - 2, count // 2):
            if idx < 0:
                continue
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, frame = cap.read()
            if ok and frame is not None:
                break
        cap.release()
        if not ok or frame is None:
            return None
        dst = _input_dir() / f"studio_tail_{uuid.uuid4().hex[:10]}.png"
        if not cv2.imwrite(str(dst), frame):
            return None
        return dst
    except Exception as exc:
        print(f"[怪兽牌组] 取视频尾帧失败：{exc}")
        return None


# --------------------------------------------------------------------------
# 路由
# --------------------------------------------------------------------------

def register_routes(prefix: str, ok, fail, body_reader) -> None:
    from server import PromptServer  # type: ignore

    routes = PromptServer.instance.routes
    P = f"{prefix}/studio"

    @routes.get(f"{P}/models")
    async def _models(request):
        force = request.query.get("force") in ("1", "true", "yes")
        try:
            scan = scan_models(force=force)
        except Exception as exc:
            return fail(f"扫描模型失败：{exc}", 500)
        return ok({"scan": scan, "recipes": list_recipes(scan)})

    @routes.get(f"{P}/recipes")
    async def _recipes(request):
        return ok(list_recipes())

    @routes.post(f"{P}/run")
    async def _run_recipe(request):
        body = await body_reader(request)
        rid = (body.get("recipe") or "").strip()
        recipe = next((r for r in RECIPES if r["id"] == rid), None)
        if not recipe:
            return fail("没有这个配方")

        scan = scan_models()
        analyzed = analyze_recipe(recipe, scan)
        if not analyzed["available"]:
            return fail("缺模型：" + "、".join(analyzed["missing"]))

        prompt = (body.get("prompt") or "").strip()
        if not prompt:
            return fail("提示词是空的")

        try:
            width = int(body.get("width") or recipe["defaultSize"][0])
            height = int(body.get("height") or recipe["defaultSize"][1])
            steps = int(body.get("steps") or recipe["steps"]["default"])
            seed = int(body.get("seed") or 0) or int(time.time() * 1000) % (2 ** 31)
        except (TypeError, ValueError):
            return fail("参数不对")

        # 尺寸按 32 取整，太小/太大都夹住
        width = max(256, min(2048, width // 32 * 32))
        height = max(256, min(2048, height // 32 * 32))
        steps = max(recipe["steps"]["min"], min(recipe["steps"]["max"], steps))

        # 图片/视频都走「工作台 + @」：和画布节点同一套规则
        workbench = [str(x) for x in (body.get("workbench") or []) if x]
        refs, final_prompt, ref_names = [], prompt, []
        guide = (body.get("guide") or "").strip()

        if recipe["id"] == "qwen_image":
            single = (body.get("ref") or "").strip()
            # 手上有外部参考图、提示词里又没 @ 时，优先用这张图（避免"上台了但被忽略"）
            if single and "@" not in prompt:
                refs, final_prompt = [single], prompt
            else:
                refs, final_prompt, ref_names = _compose_cards(prompt, workbench)
        elif recipe["kind"] == "video":
            # H3 认 <Picture 1> 这种标记；角色卡进 ref_image_N，起手帧单独一路
            refs, final_prompt, ref_names = _compose_cards(
                prompt, workbench, template="<Picture {n}>"
            )
            if not guide:
                guide = (body.get("ref") or "").strip()

        # LoRA：用户在工作室里挂的，最多 3 个；名字必须在 loras 列表里
        loras = []
        try:
            import folder_paths  # type: ignore
            available = set(folder_paths.get_filename_list("loras"))
        except Exception:
            available = set()
        for item in (body.get("loras") or [])[:3]:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            lname = str(item["name"])
            if available and lname not in available:
                return fail(f"没有这个 LoRA：{lname}")
            try:
                strength = float(item.get("strength", 0.8))
            except (TypeError, ValueError):
                strength = 0.8
            loras.append({"name": lname, "strength": max(0.0, min(2.0, strength))})

        params = {
            "prompt": final_prompt,
            "negative": (body.get("negative") or "").strip(),
            "width": width, "height": height,
            "steps": steps, "seed": seed,
            "refs": refs,
            "loras": loras,
            "ref": (body.get("ref") or "").strip(),
            "guide": guide,
        }

        if recipe["kind"] == "video":
            try:
                secs = float(body.get("seconds") or recipe["seconds"]["default"])
            except (TypeError, ValueError):
                secs = recipe["seconds"]["default"]
            fps = recipe["fps"]
            lo = int(recipe["seconds"]["min"] * fps)
            hi = int(recipe["seconds"]["max"] * fps)
            length = int(round(secs * fps / 4)) * 4
            params["length"] = max(lo, min(hi, length))
        else:
            try:
                batch = int(body.get("batch") or 1)
            except (TypeError, ValueError):
                batch = 1
            params["batch"] = max(1, min(recipe["batch"]["max"], batch))

        try:
            job = start_job(recipe, params, analyzed["picks"])
        except Exception as exc:
            return fail(f"启动失败：{exc}", 500)
        return ok(job)

    @routes.get(f"{P}/job/{{job_id}}")
    async def _job(request):
        job = snapshot(request.match_info["job_id"])
        if not job:
            return fail("任务不存在", 404)
        return ok(job)

    @routes.post(f"{P}/cancel/{{job_id}}")
    async def _cancel(request):
        return ok({"cancelled": cancel(request.match_info["job_id"])})

    @routes.post(f"{P}/upload")
    async def _upload(request):
        try:
            form = await request.post()
        except Exception:
            return fail("需要 multipart 表单")
        field = form.get("file")
        if field is None or not getattr(field, "file", None):
            return fail("没有收到文件")
        raw = field.file.read()
        if not raw:
            return fail("空文件")
        suffix = Path(field.filename or "ref.png").suffix or ".png"
        return ok({"file": stage_input_file(raw, suffix)})

    @routes.post(f"{P}/save")
    async def _save(request):
        body = await body_reader(request)
        try:
            card = save_to_card(body.get("jobId") or "", body.get("name") or "")
        except Exception as exc:
            return fail(str(exc))
        return ok(card)

    @routes.post(f"{P}/card")
    async def _card(request):
        body = await body_reader(request)
        try:
            card = create_card_from_input(body.get("name") or "",
                                          body.get("file") or "",
                                          body.get("categoryId") or "")
        except Exception as exc:
            return fail(str(exc))
        return ok(card)

    @routes.post(f"{P}/ref-from-card")
    async def _ref_from_card(request):
        body = await body_reader(request)
        try:
            name = stage_card_main(body.get("cardId") or "")
        except Exception as exc:
            return fail(str(exc))
        return ok({"file": name})

    @routes.post(f"{P}/frame")
    async def _frame(request):
        """取视频最后一帧，给接力分段当参考图。"""
        body = await body_reader(request)
        rel = (body.get("file") or "").strip().replace("\\", "/")
        sub = (body.get("subfolder") or "").strip().replace("\\", "/")
        source = body.get("source") or "output"
        if not rel:
            return fail("缺 file")
        if sub and not rel.startswith(sub + "/"):
            rel = f"{sub}/{rel}"
        base = _input_dir() if source == "input" else _output_dir()
        path = (base / rel).resolve()
        try:
            path.relative_to(base.resolve())
        except Exception:
            return fail("路径越界")
        if not path.is_file():
            return fail(f"文件不存在：{rel}")
        png = await asyncio.to_thread(_last_frame, path)
        if not png:
            return fail("读不出视频最后一帧")
        return ok({"file": png.name})

    @routes.post(f"{P}/compose")
    async def _compose(request):
        body = await body_reader(request)
        items = body.get("items")
        if not isinstance(items, list) or not items:
            return fail("没有选中任何分段")
        try:
            result = await asyncio.to_thread(compose_videos, items)
        except Exception as exc:
            return fail(str(exc))
        return ok(result)
