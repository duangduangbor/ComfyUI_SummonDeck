/**
 * 怪兽牌组 · 工作室（傻瓜模式）
 *
 * 目标：下载插件 → 打开这个面板 → 选模型 → 写一句 → 出图 / 出片。
 * 不需要新建节点、不需要连线、不需要知道 `image 1` 是什么。
 *
 * 两种配方：
 *   - Qwen 图片：比例 + 尺寸（锁比例时改一边另一边自动算）+ 参考图（可选）
 *   - H3 视频分镜：一个框 = 一段；下一段自动用上一段最后一帧；同一段可以分叉
 *
 * 和画布的关系：这里不碰画布，图是后端拼好 API 直接提交的。
 * 想自己接线就关掉面板，用原来的节点 —— 两边共用同一个卡库。
 */

import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";
import { el, injectStyle, isDarkTheme, toast, store, assetUrl } from "./cw-core.js";

const PREFIX = "/character_workbench";

async function req(path, options = {}) {
  const res = await api.fetchApi(PREFIX + path, options);
  let payload = null;
  try {
    payload = await res.json();
  } catch (e) {
    throw new Error(`接口返回异常 (${res.status})`);
  }
  if (!payload || payload.ok !== true) {
    throw new Error((payload && payload.error) || `请求失败 (${res.status})`);
  }
  return payload.data;
}

const json = (body) => ({
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body || {}),
});

const DRAFT_KEY = "cw-studio-draft";
const BOARD_KEY = "cw-studio-board";

/** 分支配色：同一段分出去的几条线各一个颜色，顺着往下继承 */
const BRANCH_COLORS = ["#d9603c", "#3f8ad4", "#5aa469", "#c060a1", "#c9a227", "#7a6ad4"];

function viewUrl(img) {
  const q = new URLSearchParams({
    filename: img.filename,
    subfolder: img.subfolder || "",
    type: img.type || "output",
  });
  return `/view?${q.toString()}`;
}

function inputUrl(name) {
  return `/view?filename=${encodeURIComponent(name)}&type=input`;
}

const snap = (v, step = 32) => Math.max(step, Math.round(v / step) * step);

/* -------------------------------------------------------------------------
   面板
   ------------------------------------------------------------------------- */

class StudioPanel {
  constructor() {
    this.recipes = [];
    this.scan = null;
    this.recipeId = "qwen_image";
    this.refFile = "";
    this.refPreview = "";
    this.job = null;
    this.poller = null;
    this.busy = false;
    this.board = null;
    this.cards = null;
    this.cardCategory = "";
    this.composeSel = [];
    this.composeResult = null;
    this.build();
  }

  /* ---------- 骨架 ---------- */

  build() {
    this.titleEl = el("div", { class: "cw-studio-title" }, [
      el("b", { text: "怪兽牌组 · 工作室" }),
      el("span", { text: "选模型，写一句，就能出图/出片 —— 不用连线" }),
    ]);

    this.statusEl = el("span", { class: "cw-studio-status", text: "" });

    this.root = el("div", { class: "cw-shell cw-studio-shell" }, [
      el("div", { class: "cw-studio-modal" }, [
        el("header", { class: "cw-studio-head" }, [
          this.titleEl,
          el("div", { class: "cw-studio-head-tools" }, [
            this.statusEl,
            el("button", {
              class: "cw-btn-lg",
              text: "自由连线 →",
              title: "关掉工作室，回到画布自己接线",
              onclick: () => this.close(),
            }),
            el("button", {
              class: "cw-iconbtn",
              text: "✕",
              title: "关闭 (Esc)",
              onclick: () => this.close(),
            }),
          ]),
        ]),
        el("div", { class: "cw-studio-body" }, [
          (this.sideEl = el("aside", { class: "cw-studio-side" })),
          (this.mainEl = el("section", { class: "cw-studio-main" })),
        ]),
      ]),
    ]);
    this.root.style.display = "none";
    document.body.append(this.root);

    this.onKey = (e) => {
      if (e.key === "Escape") this.close();
    };
  }

  /* ---------- 打开 ---------- */

  async open() {
    injectStyle();
    this.root.classList.toggle("cw-dark", isDarkTheme());
    this.root.style.display = "flex";
    document.addEventListener("keydown", this.onKey, true);
    this.statusEl.textContent = "正在盘点模型…";
    this.sideEl.replaceChildren(el("div", { class: "cw-studio-note", text: "扫描硬盘上的模型…" }));
    this.mainEl.replaceChildren();
    try {
      await this.loadModels(false);
      await this.loadCards();
    } catch (e) {
      this.statusEl.textContent = "";
      this.sideEl.replaceChildren(
        el("div", { class: "cw-studio-error" }, [
          el("b", { text: "连不上工作室后端" }),
          String(e.message || e),
        ])
      );
    }
  }

  close() {
    this.root.style.display = "none";
    document.removeEventListener("keydown", this.onKey, true);
    this.stopPoll();
  }

  get isOpen() {
    return this.root.style.display !== "none";
  }

  /* ---------- 模型 ---------- */

  async loadModels(force) {
    const data = await req(`/studio/models${force ? "?force=1" : ""}`);
    this.scan = data.scan;
    this.recipes = data.recipes || [];
    if (!this.recipes.some((r) => r.id === this.recipeId)) {
      this.recipeId = this.recipes[0]?.id || "qwen_image";
    }
    this.statusEl.textContent = `找到 ${this.scan.models.length} 个模型`;
    this.render();
  }

  get recipe() {
    return this.recipes.find((r) => r.id === this.recipeId) || this.recipes[0] || null;
  }

  render() {
    this.renderSide();
    this.renderMain();
  }

  renderSide() {
    const recipe = this.recipe;

    const recipeCards = this.recipes.map((r) =>
      el(
        "button",
        {
          class: "cw-studio-recipe" + (r.id === this.recipeId ? " is-on" : ""),
          type: "button",
          onclick: () => {
            this.recipeId = r.id;
            this.render();
          },
        },
        [
          el("b", { text: r.label }),
          el("span", { text: r.desc }),
          r.available
            ? el("i", { class: "cw-studio-ok", text: "模型齐了" })
            : el("i", { class: "cw-studio-bad", text: "缺：" + r.missing.join("、") }),
        ]
      )
    );

    const picks = recipe?.picks || {};
    const modelRow = (label, kind, value) => {
      let list = (this.scan?.models || []).filter((m) => {
        if (kind === "unet") {
          return recipe?.kind === "video" ? m.role === "video" : m.role === "image";
        }
        if (kind === "vae" && recipe?.kind === "video") {
          return m.role === "vae" && m.name.toLowerCase().includes("audio") === false;
        }
        if (kind === "audio_vae") {
          return m.role === "vae" && m.name.toLowerCase().includes("audio");
        }
        if (kind === "lora") return m.role === "lora";
        return m.role === kind;
      });
      if (!list.length) return null;
      const select = el(
        "select",
        {
          class: "cw-studio-select",
          title: value || "没有可用模型",
          onchange: (e) => {
            recipe.picks[kind] = e.target.value;
            this.renderMain();
          },
        },
        list.map((m) =>
          el("option", {
            value: m.name,
            text: `${m.name.length > 34 ? m.name.slice(0, 30) + "…" : m.name} · ${m.sizeGB}G`,
            selected: m.name === value,
          })
        )
      );
      if (value && !list.some((m) => m.name === value)) {
        select.append(el("option", { value, text: value, selected: true }));
      }
      return el("div", { class: "cw-studio-field" }, [
        el("label", { text: label }),
        select,
      ]);
    };

    this.sideEl.replaceChildren(
      el("div", { class: "cw-studio-section-title", text: "能做什么" }),
      ...recipeCards,
      recipe?.available
        ? el("div", { class: "cw-studio-section-title", text: "用的模型" })
        : el("div", { class: "cw-studio-note", text: "缺的模型补上才能开工。" }),
      ...(recipe?.available
        ? [
            modelRow("主模型", "unet", picks.unet),
            modelRow("文本编码器", "clip", picks.clip),
            modelRow("画面 VAE", "vae", picks.vae),
            recipe.kind === "video" ? modelRow("音频 VAE", "audio_vae", picks.audio_vae) : null,
            recipe.kind === "video" ? modelRow("加速 LoRA", "lora", picks.lora) : null,
          ].filter(Boolean)
        : []),
      el("div", { class: "cw-studio-section-title", text: "我的角色" }),
      this.renderCardSection(),
      el("button", {
        class: "cw-studio-small",
        text: "↻ 重新扫描硬盘",
        title: "刚下的模型不用重启，点这里重新认一遍",
        onclick: async () => {
          this.statusEl.textContent = "重新扫描中…";
          try {
            await this.loadModels(true);
          } catch (e) {
            this.statusEl.textContent = "";
            toast(`扫描失败：${e.message}`);
          }
        },
      })
    );
  }

  /* ---------- 角色卡 ---------- */

  async loadCards() {
    try {
      if (!store.lib) await store.load(true);
      this.cards = (store.lib?.cards || []).slice();
    } catch (e) {
      this.cards = [];
    }
    this.renderSide();
  }

  renderCardSection() {
    if (this.cardForm) return this.cardForm;

    const cards = this.cards || [];
    const videoMode = this.recipe?.kind === "video";
    const cats = (store.lib?.categories || []).slice();
    const active = this.cardCategory || "";
    const visible = active
      ? cards.filter((c) => (c.categoryId || "") === active)
      : cards;

    const cardNode = (card) => {
      const staged = store.isStaged(card.id);
      return el(
        "button",
        {
          class: "cw-studio-card" + (staged ? " is-staged" : ""),
          type: "button",
          title: staged
            ? `「${card.name}」在台上：提示词里 @${card.name} 引用（再点一下下台）`
            : `让「${card.name}」上台，提示词里 @${card.name} 引用`,
          onclick: () => this.toggleCard(card),
        },
        [
          el("img", {
            src: assetUrl(card.thumb || card.main || "", store.bustOf(card.id)),
            alt: "",
            loading: "lazy",
          }),
          el("span", { text: card.name || "?" }),
          staged ? el("i", { class: "cw-studio-card-on", text: "台上" }) : null,
          videoMode
            ? el("i", {
                class: "cw-studio-card-asset",
                text: "＋素材",
                title: `把「${card.name}」当作素材（视频起点）`,
                onclick: (e) => {
                  e.stopPropagation();
                  this.useCardAsAsset(card);
                },
              })
            : null,
        ]
      );
    };

    // 分类放在卡片上方，点一下切换
    const tab = (id, name, color, count) =>
      el(
        "button",
        {
          class: "cw-studio-cat-tab" + (active === id ? " is-on" : ""),
          type: "button",
          title: `${name}（${count}）`,
          onclick: () => {
            this.cardCategory = id;
            this.renderSide();
          },
        },
        [
          color
            ? el("i", { class: "cw-studio-cat-dot", style: `background:${color}` })
            : null,
          el("span", { text: name }),
          el("em", { text: String(count) }),
        ]
      );

    const tabs = el("div", { class: "cw-studio-cat-tabs" }, [
      tab("", "全部", "", cards.length),
      ...cats.map((cat) =>
        tab(
          cat.id,
          cat.name || "分类",
          cat.color || "",
          cards.filter((c) => (c.categoryId || "") === cat.id).length
        )
      ),
    ]);

    const grid = el(
      "div",
      { class: "cw-studio-card-grid" },
      visible.length
        ? visible.map(cardNode)
        : [
            el("div", {
              class: "cw-studio-note",
              text: active ? "这个分类还没有卡" : "还没有角色卡，点下面新建一个。",
            }),
          ]
    );

    return el("div", { class: "cw-studio-cards" }, [
      tabs,
      grid,
      el("button", {
        class: "cw-studio-small",
        text: "＋ 新建角色",
        title: "传一张图、起个名字、选个分类，就能在提示词里 @ 它",
        onclick: () => this.openCardForm(),
      }),
    ]);
  }

  async toggleCard(card) {
    try {
      await store.toggleStage(card.id);
      this.renderSide();
      this.renderWorkbench();
      if (store.isStaged(card.id)) {
        toast(`「${card.name}」上台了，提示词里 @${card.name} 引用`);
      }
    } catch (e) {
      toast(`上台失败：${e.message}`);
    }
  }

  async useCardAsAsset(card) {
    try {
      const { file } = await req("/studio/ref-from-card", json({ cardId: card.id }));
      const board = this.loadBoard();
      board.nodes.push({
        id: this.newId(),
        parentId: null,
        asset: true,
        label: "源",
        prompt: "",
        tail: file,
        video: null,
        status: "idle",
      });
      this.saveBoard();
      this.renderMain();
      toast(`「${card.name}」已放进素材，点「接一段」开始`);
    } catch (e) {
      toast(`用不了这张卡：${e.message}`);
    }
  }

  /* ---------- LoRA ---------- */

  loraSection(list, onChange) {
    const all = (this.scan?.models || []).filter((m) => m.role === "lora");
    const wrap = el("div", { class: "cw-studio-loras" });
    if (!all.length) {
      wrap.append(el("span", { class: "cw-studio-wb-empty", text: "没有 LoRA 模型" }));
      return wrap;
    }
    list.forEach((item, index) => {
      const select = el(
        "select",
        {
          class: "cw-studio-select cw-studio-lora-select",
          onchange: (e) => {
            item.name = e.target.value;
            onChange();
          },
        },
        [
          el("option", { value: "", text: "选一个 LoRA" }),
          ...all.map((m) =>
            el("option", {
              value: m.name,
              text: `${m.name}${m.family && m.family !== "unknown" ? ` · ${m.family}` : ""}`,
              selected: m.name === item.name,
            })
          ),
        ]
      );
      const strength = el("input", {
        type: "number",
        class: "cw-studio-lora-str",
        min: 0, max: 2, step: 0.05,
        value: item.strength ?? 0.8,
        title: "强度：一般 0.6~1.0",
        onchange: (e) => {
          item.strength = Math.max(0, Math.min(2, parseFloat(e.target.value) || 0));
          e.target.value = item.strength;
          onChange();
        },
      });
      wrap.append(
        el("div", { class: "cw-studio-lora-row" }, [
          select,
          strength,
          el("button", {
            class: "cw-studio-lora-x",
            text: "×",
            title: "移除这个 LoRA",
            onclick: () => {
              list.splice(index, 1);
              onChange();
            },
          }),
        ])
      );
    });
    if (list.length < 3) {
      wrap.append(
        el("button", {
          class: "cw-studio-small",
          text: "＋ 加 LoRA",
          onclick: () => {
            list.push({ name: all[0]?.name || "", strength: 0.8 });
            onChange();
          },
        })
      );
    }
    return wrap;
  }

  /* ---------- 工作台 ---------- */

  renderWorkbench() {
    if (!this.wbEl) return;
    const staged = store.stagedCards || [];
    const video = this.recipe?.kind === "video";
    const limit = video ? 4 : 3;
    if (!staged.length) {
      this.wbEl.replaceChildren(
        el("span", {
          class: "cw-studio-wb-empty",
          text: video
            ? "点左边「我的角色」让卡上台；在段落提示词里 @名字 引用（最多 4 个）"
            : "点左边「我的角色」让卡上台；提示词里打 @名字 引用（最多 3 个角色）",
        })
      );
      return;
    }
    this.wbEl.replaceChildren(
      ...staged.map((card) =>
        el(
          "button",
          {
            class: "cw-studio-wb-chip",
            type: "button",
            title: video
              ? `把 @${card.name} 插到当前段落的提示词`
              : `插入 @${card.name}`,
            onclick: () => this.insertMention(card.name),
          },
          [
            card.thumb || card.main
              ? el("img", { src: assetUrl(card.thumb || card.main, store.bustOf(card.id)), alt: "" })
              : null,
            el("span", { text: `@${card.name}` }),
          ]
        )
      ),
      el("span", {
        class: "cw-studio-wb-hint" + (staged.length > limit ? " is-warn" : ""),
        text: `${staged.length}/${limit}`,
        title: video ? "H3 最多 4 路角色参考" : "Qwen 编辑最多吃 3 路参考图",
      })
    );
  }

  insertMention(name) {
    if (this.recipe?.kind === "video") {
      const node = (this.board?.nodes || []).find(
        (n) => n.id === this.activeSegId && !n.asset
      );
      if (!node) return toast("先点某一段下面的提示词框，再点角色");
      const ta = this.mainEl.querySelector(`[data-id="${node.id}"] .cw-node-prompt`);
      if (!ta) return;
      const pos = ta.selectionStart ?? ta.value.length;
      const before = ta.value.slice(0, pos);
      const after = ta.value.slice(pos);
      ta.value = `${before}@${name} ${after}`;
      ta.selectionStart = ta.selectionEnd = pos + name.length + 2;
      node.prompt = ta.value;
      this.saveBoard();
      ta.focus();
      return;
    }

    const ta = this.promptEl;
    if (!ta) return;
    const pos = ta.selectionStart ?? ta.value.length;
    const before = ta.value.slice(0, pos);
    const after = ta.value.slice(pos);
    const chunk = `@${name} `;
    ta.value = before + chunk + after;
    ta.selectionStart = ta.selectionEnd = pos + chunk.length;
    this.saveDraft({ prompt: ta.value });
    ta.focus();
  }

  async useCardAsAsset(card) {
    try {
      const { file } = await req("/studio/ref-from-card", json({ cardId: card.id }));
      const board = this.loadBoard();
      board.nodes.push({
        id: this.newId(),
        parentId: null,
        asset: true,
        label: "源",
        prompt: "",
        tail: file,
        video: null,
        status: "idle",
      });
      this.saveBoard();
      this.renderMain();
      toast(`「${card.name}」已放进素材，点「接一段」开始`);
    } catch (e) {
      toast(`用不了这张卡：${e.message}`);
    }
  }

  openCardForm() {
    const nameInput = el("input", {
      class: "cw-studio-input",
      placeholder: "角色名（以后提示词里 @ 它）",
    });
    const categorySelect = el(
      "select",
      { class: "cw-studio-select" },
      (store.lib?.categories || []).map((cat) =>
        el("option", { value: cat.id, text: cat.name || "分类" })
      )
    );
    const fileInput = el("input", { type: "file", accept: "image/*" });
    fileInput.style.display = "none";

    const submit = async () => {
      const name = nameInput.value.trim();
      const file = fileInput.files?.[0];
      if (!name) return toast("先起个名字");
      if (!file) return toast("选一张底稿图");
      try {
        const form = new FormData();
        form.append("file", file, file.name);
        const up = await req("/studio/upload", { method: "POST", body: form });
        await req(
          "/studio/card",
          json({ name, file: up.file, categoryId: categorySelect.value || "" })
        );
        await store.load(true);
        this.cards = (store.lib?.cards || []).slice();
        this.cardForm = null;
        this.renderSide();
        toast(`「${name}」建好了`);
      } catch (e) {
        toast(`建卡失败：${e.message}`);
      }
    };

    this.cardForm = el("div", { class: "cw-studio-card-form" }, [
      nameInput,
      categorySelect,
      el("div", { class: "cw-studio-card-form-row" }, [
        el("button", { class: "cw-studio-small", text: "选图并创建", onclick: () => fileInput.click() }),
        el("button", {
          class: "cw-studio-small",
          text: "取消",
          onclick: () => {
            this.cardForm = null;
            this.renderSide();
          },
        }),
      ]),
    ]);
    fileInput.addEventListener("change", () => {
      if (fileInput.files?.length) submit();
    });
    document.body.append(fileInput);
    this.renderSide();
    nameInput.focus();
  }

  /* ---------- 草稿 ---------- */

  draft() {
    let saved = {};
    try {
      saved = JSON.parse(localStorage.getItem(DRAFT_KEY) || "{}") || {};
    } catch (e) {
      saved = {};
    }
    const recipe = this.recipe;
    const def = recipe?.defaultSize || [1024, 640];
    const savedW = Number(saved.width) || def[0];
    const savedH = Number(saved.height) || def[1];
    return {
      width: savedW,
      height: savedH,
      ratio: Array.isArray(saved.ratio) ? saved.ratio : recipe?.defaultRatio || [1, 1],
      locked: saved.locked === undefined ? true : !!saved.locked,
      steps: saved.steps || recipe?.steps?.default || 12,
      batch: saved.batch || 1,
      loras: Array.isArray(saved.loras) ? saved.loras : [],
      seed: saved.seed === undefined ? -1 : saved.seed,
      prompt: saved.prompt || "",
      seconds: saved.seconds || recipe?.seconds?.default || 5,
      res: saved.res || recipe?.defaultRes || 240,
    };
  }

  saveDraft(patch) {
    const next = { ...this.draft(), ...patch };
    try {
      localStorage.setItem(DRAFT_KEY, JSON.stringify(next));
    } catch (e) {
      /* 隐私模式写不进去就算了 */
    }
  }

  /* ---------- 主区 ---------- */

  renderMain() {
    const recipe = this.recipe;
    if (!recipe) return;
    if (recipe.kind === "video") return this.renderVideoMain();
    return this.renderImageMain();
  }

  /* ======================= 图片 ======================= */

  renderImageMain() {
    const recipe = this.recipe;
    const main = this.mainEl;
    const draft = this.draft();

    const ratioChips = (recipe?.ratios || []).map(([rw, rh]) => {
      const on =
        draft.ratio[0] === rw && draft.ratio[1] === rh;
      return el("button", {
        class: "cw-studio-chip" + (on ? " is-on" : ""),
        type: "button",
        text: `${rw}:${rh}`,
        onclick: () => {
          const width = this.draft().width;
          const height = snap((width * rh) / rw);
          this.saveDraft({ ratio: [rw, rh], width, height });
          this.renderMain();
        },
      });
    });

    const widthInput = el("input", {
      type: "number",
      min: 256, max: 2048, step: 32,
      value: draft.width,
      onchange: (e) => {
        let w = Math.max(256, Math.min(2048, parseInt(e.target.value || "0", 10) || 256));
        w = snap(w);
        const cur = this.draft();
        const h = cur.locked ? snap((w * cur.ratio[1]) / cur.ratio[0]) : cur.height;
        this.saveDraft({ width: w, height: h });
        this.renderMain();
      },
    });

    const heightInput = el("input", {
      type: "number",
      min: 256, max: 2048, step: 32,
      value: draft.height,
      onchange: (e) => {
        let h = Math.max(256, Math.min(2048, parseInt(e.target.value || "0", 10) || 256));
        h = snap(h);
        const cur = this.draft();
        const w = cur.locked ? snap((h * cur.ratio[0]) / cur.ratio[1]) : cur.width;
        this.saveDraft({ width: w, height: h });
        this.renderMain();
      },
    });

    const lockBox = el("input", {
      type: "checkbox",
      checked: draft.locked,
      onchange: (e) => this.saveDraft({ locked: e.target.checked }),
    });

    const num = (key, label, min, max) =>
      el("div", { class: "cw-studio-num" }, [
        el("label", { text: label }),
        el("input", {
          type: "number",
          min, max, step: 1,
          value: draft[key],
          onchange: (e) => {
            const v = Math.max(min, Math.min(max, parseInt(e.target.value || "0", 10) || min));
            this.saveDraft({ [key]: v });
            e.target.value = v;
          },
        }),
      ]);

    // 参考图
    this.refZone = el("div", {
      class: "cw-studio-ref" + (this.refFile ? " is-filled" : ""),
      title: "有参考图就是改图，没有就是纯文字出图",
      onclick: () => this.pickRef(),
    });
    if (this.refFile) {
      this.refZone.append(
        el("img", { src: this.refPreview || inputUrl(this.refFile), alt: "" }),
        el("button", {
          class: "cw-studio-ref-x",
          text: "×",
          title: "去掉参考图",
          onclick: (e) => {
            e.stopPropagation();
            this.refFile = "";
            this.refPreview = "";
            this.renderMain();
          },
        })
      );
    } else {
      this.refZone.append(
        el("span", { class: "cw-studio-ref-plus", text: "＋" }),
        el("span", { class: "cw-studio-ref-tip", text: "拖图 / 点这里选参考图（可选）" })
      );
    }

    this.promptEl = el("textarea", {
      class: "cw-studio-prompt",
      placeholder: "写一句你想要的画面。例如：把这只睡着的狐狸改成睁眼看镜头，背景换成雪夜松林，真实摄影。",
      oninput: (e) => this.saveDraft({ prompt: e.target.value }),
    });
    this.promptEl.value = draft.prompt || "";

    this.resultEl = el("div", { class: "cw-studio-results" });
    this.renderResults(this.resultEl);

    this.runBtn = el("button", {
      class: "cw-btn-lg cw-primary cw-studio-run",
      text: recipe?.available ? "生成" : "缺模型，先补上",
      onclick: () => this.run(),
    });
    if (!recipe?.available) this.runBtn.disabled = true;

    this.progressEl = el("div", { class: "cw-studio-progress", text: "" });

    main.replaceChildren(
      el("div", { class: "cw-studio-row" }, [
        el("span", { class: "cw-studio-label", text: "比例" }),
        el("div", { class: "cw-studio-chips" }, ratioChips),
      ]),
      el("div", { class: "cw-studio-row" }, [
        el("span", { class: "cw-studio-label", text: "尺寸" }),
        el("div", { class: "cw-studio-size" }, [
          widthInput,
          el("span", { class: "cw-studio-x", text: "×" }),
          heightInput,
          el("label", { class: "cw-studio-check" }, [lockBox, el("span", { text: "锁比例" })]),
        ]),
      ]),
      el("div", { class: "cw-studio-row" }, [
        num("steps", "步数", recipe?.steps?.min ?? 4, recipe?.steps?.max ?? 40),
        num("batch", "张数", 1, recipe?.batch?.max ?? 4),
        el("label", { class: "cw-studio-check" }, [
          el("input", {
            type: "checkbox",
            checked: draft.seed === -1,
            onchange: (e) => {
              this.saveDraft({ seed: e.target.checked ? -1 : 123456789 });
              this.renderMain();
            },
          }),
          el("span", { text: "每次随机种子" }),
        ]),
      ]),
      el("div", { class: "cw-studio-row cw-studio-row-ref" }, [
        el("span", { class: "cw-studio-label", text: "参考图" }),
        this.refZone,
      ]),
      el("div", { class: "cw-studio-row cw-studio-row-wb" }, [
        el("span", { class: "cw-studio-label", text: "工作台" }),
        (this.wbEl = el("div", { class: "cw-studio-wb" })),
      ]),
      el("div", { class: "cw-studio-row cw-studio-row-lora" }, [
        el("span", { class: "cw-studio-label", text: "LoRA" }),
        this.loraSection(draft.loras, () => {
          this.saveDraft({ loras: draft.loras });
          this.renderMain();
        }),
      ]),
      el("div", { class: "cw-studio-prompt-wrap" }, [this.promptEl]),
      el("div", { class: "cw-studio-actions" }, [this.runBtn, this.progressEl]),
      this.resultEl
    );

    this.renderWorkbench();
    this.bindDrop(this.refZone, (file) => this.uploadRef(file));
  }

  /* ======================= 视频分镜 ======================= */

  loadBoard() {
    if (this.board) return this.board;
    let saved = null;
    try {
      saved = JSON.parse(localStorage.getItem(BOARD_KEY) || "null");
    } catch (e) {
      saved = null;
    }
    const recipe = this.recipe;
    this.board = saved && Array.isArray(saved.nodes)
      ? saved
      : {
          nodes: [],
          ratio: recipe?.defaultRatio || [16, 9],
          width: recipe?.defaultSize?.[0] || 448,
          height: recipe?.defaultSize?.[1] || 256,
          locked: true,
          seconds: recipe?.seconds?.default || 5,
          steps: recipe?.steps?.default || 6,
        };
    if (!this.board.ratio) this.board.ratio = recipe?.defaultRatio || [16, 9];
    if (!this.board.width || !this.board.height) {
      // 老分镜只存了 res（短边），补算成宽高
      const [rw, rh] = this.board.ratio;
      const res = this.board.res || recipe?.defaultRes || 240;
      this.board.width = rw >= rh ? snap((res * rw) / rh) : snap(res);
      this.board.height = rw >= rh ? snap(res) : snap((res * rh) / rw);
    }
    if (this.board.locked === undefined) this.board.locked = true;
    if (!this.board.seconds) this.board.seconds = recipe?.seconds?.default || 5;
    if (!this.board.steps) this.board.steps = recipe?.steps?.default || 6;
    if (!Array.isArray(this.board.loras)) this.board.loras = [];
    return this.board;
  }

  saveBoard() {
    try {
      localStorage.setItem(BOARD_KEY, JSON.stringify(this.board));
    } catch (e) {
      /* 忽略 */
    }
  }

  boardSize() {
    return [this.board.width || 448, this.board.height || 256];
  }

  renderVideoMain() {
    const recipe = this.recipe;
    const board = this.loadBoard();
    const main = this.mainEl;

    // 顶部参数条
    const ratioChips = (recipe?.ratios || []).map(([rw, rh]) => {
      const on = board.ratio?.[0] === rw && board.ratio?.[1] === rh;
      return el("button", {
        class: "cw-studio-chip" + (on ? " is-on" : ""),
        type: "button",
        text: `${rw}:${rh}`,
        onclick: () => {
          board.ratio = [rw, rh];
          if (board.locked) board.height = snap((board.width * rh) / rw);
          this.saveBoard();
          this.renderMain();
        },
      });
    });

    const num = (key, label, min, max, step = 1) =>
      el("div", { class: "cw-studio-num" }, [
        el("label", { text: label }),
        el("input", {
          type: "number",
          min, max, step,
          value: board[key],
          onchange: (e) => {
            const v = Math.max(min, Math.min(max, parseFloat(e.target.value || "0") || min));
            board[key] = v;
            this.saveBoard();
            this.renderMain();
          },
        }),
      ]);

    // 尺寸：和图片一样，比例 + 可自行输入 + 锁比例
    const widthInput = el("input", {
      type: "number",
      min: 256, max: 2048, step: 32,
      value: board.width,
      onchange: (e) => {
        const w = snap(Math.max(256, Math.min(2048, parseInt(e.target.value || "0", 10) || 256)));
        board.width = w;
        if (board.locked) board.height = snap((w * board.ratio[1]) / board.ratio[0]);
        this.saveBoard();
        this.renderMain();
      },
    });
    const heightInput = el("input", {
      type: "number",
      min: 256, max: 2048, step: 32,
      value: board.height,
      onchange: (e) => {
        const h = snap(Math.max(256, Math.min(2048, parseInt(e.target.value || "0", 10) || 256)));
        board.height = h;
        if (board.locked) board.width = snap((h * board.ratio[0]) / board.ratio[1]);
        this.saveBoard();
        this.renderMain();
      },
    });
    const lockBox = el("input", {
      type: "checkbox",
      checked: board.locked,
      onchange: (e) => {
        board.locked = e.target.checked;
        this.saveBoard();
        this.renderMain();
      },
    });

    const toolbar = el("div", { class: "cw-board-toolbar" }, [
      el("div", { class: "cw-studio-row" }, [
        el("span", { class: "cw-studio-label", text: "比例" }),
        el("div", { class: "cw-studio-chips" }, ratioChips),
      ]),
      el("div", { class: "cw-studio-row" }, [
        el("span", { class: "cw-studio-label", text: "尺寸" }),
        el("div", { class: "cw-studio-size" }, [
          widthInput,
          el("span", { class: "cw-studio-x", text: "×" }),
          heightInput,
          el("label", { class: "cw-studio-check" }, [lockBox, el("span", { text: "锁比例" })]),
        ]),
      ]),
      el("div", { class: "cw-studio-row" }, [
        num("seconds", "每段秒数", recipe?.seconds?.min ?? 1, recipe?.seconds?.max ?? 15, 1),
        num("steps", "步数", recipe?.steps?.min ?? 2, recipe?.steps?.max ?? 20, 1),
        el("button", {
          class: "cw-studio-small cw-board-clear",
          text: "清空分镜",
          onclick: () => {
            if (!board.nodes.length) return;
            if (!confirm("清空整个分镜？生成过的视频还会留在 output 里，但这里的分支会没。")) return;
            board.nodes = [];
            this.saveBoard();
            this.renderMain();
          },
        }),
      ]),
    ]);

    const boardEl = el("div", { class: "cw-board" });
    this.renderBoard(boardEl);

    // 视频也有工作台：台上角色进 ref_image_N（角色参考），起手帧单独走 AddGuide
    const wbRow = el("div", { class: "cw-studio-row cw-studio-row-wb" }, [
      el("span", { class: "cw-studio-label", text: "工作台" }),
      (this.wbEl = el("div", { class: "cw-studio-wb" })),
    ]);
    const loraRow = el("div", { class: "cw-studio-row cw-studio-row-lora" }, [
      el("span", { class: "cw-studio-label", text: "LoRA" }),
      this.loraSection(board.loras, () => {
        this.saveBoard();
        this.renderMain();
      }),
    ]);

    main.replaceChildren(toolbar, wbRow, loraRow, this.renderComposeBar(), boardEl);
    this.renderWorkbench();
  }

  /* ---------- 多段合成 ---------- */

  renderComposeBar() {
    const host = el("div", { class: "cw-compose-bar" });
    const picked = this.composeSel
      .map((id) => this.board.nodes.find((n) => n.id === id))
      .filter((n) => n && n.video);

    if (picked.length) {
      host.classList.add("is-on");
      host.append(
        el("span", {
          class: "cw-compose-info",
          text:
            `已勾选 ${picked.length} 段：` +
            picked.map((n, i) => `${i + 1}. ${n.label}`).join("  "),
        }),
        el("button", {
          class: "cw-studio-small cw-node-run",
          text: picked.length >= 2 ? "按顺序合成" : "至少勾两段",
          disabled: picked.length < 2,
          onclick: () => this.composeVideos(),
        }),
        el("button", {
          class: "cw-studio-small",
          text: "清空勾选",
          onclick: () => {
            this.composeSel = [];
            this.renderMain();
          },
        })
      );
    }

    if (this.composeResult) {
      const r = this.composeResult;
      host.classList.add("is-on");
      host.append(
        el("div", { class: "cw-compose-result" }, [
          el("video", { src: r.url, controls: true, preload: "metadata" }),
          el("div", { class: "cw-compose-links" }, [
            el("a", { class: "cw-studio-small", href: r.url, target: "_blank", text: "看大图 / 下载" }),
            el("span", { class: "cw-studio-note", text: `${r.sizeMB ?? "?"} MB` }),
            el("button", {
              class: "cw-studio-small",
              text: "清掉结果",
              onclick: () => {
                this.composeResult = null;
                this.renderMain();
              },
            }),
          ]),
        ])
      );
    }
    return host;
  }

  async composeVideos() {
    const picked = this.composeSel
      .map((id) => this.board.nodes.find((n) => n.id === id))
      .filter((n) => n && n.video);
    if (picked.length < 2) return toast("至少勾两段有视频的分镜");
    try {
      const res = await req(
        "/studio/compose",
        json({
          items: picked.map((n) => ({
            file: n.video.filename,
            subfolder: n.video.subfolder || "",
          })),
        })
      );
      this.composeResult = res;
      this.renderMain();
      toast("合成好了");
    } catch (e) {
      toast(`合成失败：${e.message}`);
    }
  }

  renderBoard(host) {
    const board = this.board;
    if (!board.nodes.length) {
      const zone = el("div", { class: "cw-board-empty" }, [
        el("div", { class: "cw-board-empty-plus", text: "＋" }),
        el("b", { text: "拖一张图片或视频进来，开始第一段" }),
        el("span", {
          text: "之后每一段自动用上一段的最后一帧接着生成；同一段点「分叉」可以试不同走向。",
        }),
      ]);
      this.bindDrop(zone, async (file) => {
        const node = { id: this.newId(), parentId: null, asset: true, label: "源", prompt: "", tail: "", video: null, status: "idle" };
        board.nodes.push(node);
        this.saveBoard();
        await this.uploadAsset(node.id, file);
      });
      host.replaceChildren(zone);
      return;
    }

    // 按深度分列
    const byParent = new Map();
    for (const n of board.nodes) {
      const key = n.parentId || "__root__";
      if (!byParent.has(key)) byParent.set(key, []);
      byParent.get(key).push(n);
    }
    const depthOf = (n) => {
      let d = 0;
      let cur = n;
      const seen = new Set();
      while (cur?.parentId && !seen.has(cur.parentId)) {
        seen.add(cur.parentId);
        cur = board.nodes.find((x) => x.id === cur.parentId);
        d += 1;
      }
      return d;
    };
    const maxDepth = Math.max(0, ...board.nodes.map(depthOf));

    const cols = [];
    for (let d = 0; d <= maxDepth; d++) {
      const nodes = board.nodes
        .filter((n) => depthOf(n) === d)
        .sort((a, b) => (a.order || 0) - (b.order || 0));
      if (!nodes.length) continue;
      cols.push(
        el("div", { class: "cw-board-col" }, [
          el("div", { class: "cw-board-col-title", text: d === 0 ? "素材 / 起点" : `第 ${d} 段` }),
          ...nodes.map((n) => this.renderCard(n)),
        ])
      );
    }

    host.replaceChildren(el("div", { class: "cw-board-cols" }, cols));
  }

  renderCard(node) {
    const board = this.board;
    const [w, h] = this.boardSize();
    const isAsset = !!node.asset;
    const color = node.color || "var(--cw-line-strong)";

    const media = el("div", {
      class: "cw-node-media",
      style: node.mediaH ? `height:${node.mediaH}px;aspect-ratio:auto;` : null,
    });
    if (node.video) {
      media.append(
        el("video", {
          src: viewUrl(node.video),
          // 用尾帧当封面：headless / 未播放时不会是一块黑
          poster: node.tail ? inputUrl(node.tail) : "",
          controls: true,
          muted: true,
          preload: "metadata",
          playsinline: true,
        })
      );
    } else if (node.tail) {
      media.append(el("img", { src: inputUrl(node.tail), alt: "" }));
    } else {
      media.append(el("span", { class: "cw-node-media-tip", text: "还没有画面" }));
    }

    const stateText = {
      idle: isAsset ? "素材" : "待生成",
      running: "生成中…",
      done: "完成",
      failed: "失败",
    }[node.status || "idle"] || "";

    const selIndex = this.composeSel.indexOf(node.id);
    const selectable = !isAsset && node.video;
    const check = selectable
      ? el("input", {
          type: "checkbox",
          class: "cw-node-check",
          checked: selIndex >= 0,
          title: "勾选用来合成；按勾选先后排序",
          onclick: (e) => e.stopPropagation(),
          onchange: (e) => {
            if (e.target.checked) {
              if (!this.composeSel.includes(node.id)) this.composeSel.push(node.id);
            } else {
              this.composeSel = this.composeSel.filter((x) => x !== node.id);
            }
            this.renderMain();
          },
        })
      : null;

    const head = el("div", { class: "cw-node-card-head" }, [
      check,
      el("span", { class: "cw-node-label", text: node.label || "?" }),
      selIndex >= 0
        ? el("i", { class: "cw-node-sel-order", text: String(selIndex + 1) })
        : null,
      el("span", {
        class: "cw-node-state" + (node.status === "failed" ? " is-bad" : ""),
        text: node.error ? "失败" : stateText,
      }),
    ]);

    const body = [];
    if (!isAsset) {
      const ta = el("textarea", {
        class: "cw-node-prompt",
        placeholder: "这一段发生什么？例如：狐狸转头看向镜头，雪越下越大",
        onfocus: () => {
          this.activeSegId = node.id;
        },
        oninput: (e) => {
          node.prompt = e.target.value;
          this.saveBoard();
        },
      });
      ta.value = node.prompt || "";
      body.push(ta);
    } else {
      body.push(
        el("div", { class: "cw-node-asset-tip", text: "素材：拖图/视频替换，或点下面「接一段」开始生成" })
      );
    }

    if (node.error) {
      body.push(el("div", { class: "cw-node-err", text: node.error.slice(0, 120) }));
    }

    const actions = el("div", { class: "cw-node-card-actions" });
    if (isAsset) {
      actions.append(
        el("button", {
          class: "cw-studio-small",
          text: "替换素材",
          onclick: () => this.pickAsset(node.id),
        })
      );
    } else {
      actions.append(
        el("button", {
          class: "cw-studio-small cw-node-run",
          text: node.video ? "重生成" : "生成这段",
          disabled: this.busy,
          onclick: () => this.generateVideo(node),
        })
      );
      actions.append(
        el("button", {
          class: "cw-studio-small",
          text: "删除",
          onclick: () => this.removeNode(node.id),
        })
      );
    }
    actions.append(
      el("button", {
        class: "cw-studio-small cw-node-add",
        text: "＋ 接一段",
        title: "在这一段后面接一段；同一段点多次就是分叉",
        onclick: () => this.addChild(node.id),
      })
    );

    const cardEl = el(
      "div",
      {
        class: "cw-node-card" + (node.status === "running" ? " is-running" : ""),
        style: `--branch:${color};${node.w ? `width:${node.w}px;` : ""}`,
        dataset: { id: node.id },
      },
      [
        head,
        media,
        ...body,
        actions,
        el("div", {
          class: "cw-node-meta",
          text: isAsset
            ? `${board.seconds}s · ${w}×${h} · 素材`
            : `${board.seconds}s · ${w}×${h} · ${board.steps} 步 · 起手：${
                node.refFile ? "上一段尾帧" : "无"
              } · 角色：${
                (node.prompt || "").includes("@")
                  ? "@ 指定"
                  : `${(store.stagedCards || []).length} 个`
              }`,
        }),
        el("div", { class: "cw-node-resize", title: "拖动调整卡片和预览框大小" }),
      ]
    );

    // 卡片右下角拖动把手：同时改卡片宽度和预览框高度
    const grip = cardEl.querySelector(".cw-node-resize");
    grip.addEventListener("pointerdown", (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      const startX = ev.clientX;
      const startY = ev.clientY;
      const startW = cardEl.getBoundingClientRect().width;
      const startH = media.getBoundingClientRect().height;
      const move = (e2) => {
        const nw = Math.round(Math.max(200, Math.min(560, startW + e2.clientX - startX)));
        const nh = Math.round(Math.max(110, Math.min(500, startH + e2.clientY - startY)));
        node.w = nw;
        node.mediaH = nh;
        cardEl.style.width = `${nw}px`;
        media.style.height = `${nh}px`;
        media.style.aspectRatio = "auto";
      };
      const up = () => {
        window.removeEventListener("pointermove", move);
        window.removeEventListener("pointerup", up);
        this.saveBoard();
      };
      window.addEventListener("pointermove", move);
      window.addEventListener("pointerup", up);
    });

    return cardEl;
  }

  newId() {
    return "n_" + Math.random().toString(36).slice(2, 9);
  }

  addChild(parentId) {
    const board = this.board;
    const parent = board.nodes.find((n) => n.id === parentId);
    if (!parent) return;
    if (!parent.tail) {
      toast("这一段还没有画面，先拖素材或先生成上一段");
      return;
    }
    const siblings = board.nodes.filter((n) => n.parentId === parentId);
    const order = siblings.length;
    const node = {
      id: this.newId(),
      parentId,
      asset: false,
      label: `${parent.label}.${order + 1}`.replace(/^源\./, ""),
      prompt: "",
      tail: "",
      refFile: parent.tail,
      video: null,
      status: "idle",
      color: BRANCH_COLORS[(parent.colorIndex ?? 0) + order % BRANCH_COLORS.length] || BRANCH_COLORS[order % BRANCH_COLORS.length],
      colorIndex: (parent.colorIndex ?? 0) + order,
      order,
    };
    board.nodes.push(node);
    this.saveBoard();
    this.renderMain();
  }

  removeNode(id) {
    const board = this.board;
    const kill = new Set([id]);
    let changed = true;
    while (changed) {
      changed = false;
      for (const n of board.nodes) {
        if (n.parentId && kill.has(n.parentId) && !kill.has(n.id)) {
          kill.add(n.id);
          changed = true;
        }
      }
    }
    board.nodes = board.nodes.filter((n) => !kill.has(n.id));
    this.saveBoard();
    this.renderMain();
  }

  /* ---------- 素材 ---------- */

  pickAsset(nodeId) {
    if (!this.assetInput) {
      const input = el("input", { type: "file", accept: "image/*,video/*" });
      input.style.display = "none";
      input.addEventListener("change", async () => {
        const file = input.files?.[0];
        input.value = "";
        if (file) await this.uploadAsset(this._assetTarget, file);
      });
      document.body.append(input);
      this.assetInput = input;
    }
    this._assetTarget = nodeId;
    this.assetInput.click();
  }

  async uploadAsset(nodeId, file) {
    const node = this.board.nodes.find((n) => n.id === nodeId);
    if (!node) return;
    const isVideo = String(file.type || "").startsWith("video/");
    node.status = "running";
    this.saveBoard();
    this.renderMain();
    try {
      const form = new FormData();
      form.append("file", file, file.name);
      const data = await req("/studio/upload", { method: "POST", body: form });
      if (isVideo) {
        // 视频：抽最后一帧当这一段的“尾巴”，下一段从这里接
        const frame = await req("/studio/frame", json({ file: data.file, source: "input" }));
        node.tail = frame.file;
        node.assetVideo = { filename: data.file, subfolder: "", type: "input" };
      } else {
        node.tail = data.file;
      }
      node.status = "idle";
      node.error = "";
      this.saveBoard();
      // 素材换新了，后面还没生成的段跟着换参考图
      this.inheritTail(nodeId, node.tail);
      this.renderMain();
    } catch (e) {
      node.status = "failed";
      node.error = String(e.message || e);
      this.saveBoard();
      this.renderMain();
    }
  }

  /** 父节点换了尾巴：所有还没生成的子节点跟着更新参考图 */
  inheritTail(parentId, tail) {
    const board = this.board;
    for (const n of board.nodes) {
      if (n.parentId === parentId && !n.video && !n.asset) {
        n.refFile = tail;
      }
    }
  }

  /* ---------- 生成一段 ---------- */

  async generateVideo(node) {
    if (this.busy) return toast("正在生成另一段，等一下");
    const recipe = this.recipe;
    if (!node.refFile) return toast("这一段没有参考图，先接在素材或上一段后面");
    const prompt = (node.prompt || "").trim();
    if (!prompt) return toast("给这一段写一句提示词");
    const [w, h] = this.boardSize();

    this.busy = true;
    node.status = "running";
    node.error = "";
    this.saveBoard();
    this.renderMain();

    try {
      const job = await req(
        "/studio/run",
        json({
          recipe: recipe.id,
          prompt,
          width: w,
          height: h,
          seconds: this.board.seconds,
          steps: this.board.steps,
          seed: 0,
          // 起手帧 = 上一段尾帧 / 素材图；角色参考 = 台上卡（@ 指定顺序）
          guide: node.refFile || "",
          workbench: (store.stagedCards || []).map((c) => c.id),
          loras: this.board.loras || [],
        })
      );
      node.jobId = job.id;
      this.saveBoard();
      this.watchVideo(node.id, job.id);
    } catch (e) {
      this.busy = false;
      node.status = "failed";
      node.error = String(e.message || e);
      this.saveBoard();
      this.renderMain();
    }
  }

  watchVideo(nodeId, jobId) {
    this.stopPoll();
    const started = Date.now();
    const tick = async () => {
      try {
        const job = await req(`/studio/job/${jobId}`);
        const node = this.board.nodes.find((n) => n.id === nodeId);
        if (!node) return this.stopPoll();
        const secs = Math.round((Date.now() - started) / 1000);
        const pending = this.mainEl.querySelector(`[data-id="${nodeId}"] .cw-node-state`);
        if (pending) pending.textContent = `生成中 ${secs}s`;
        if (job.status === "done") {
          this.stopPoll();
          this.busy = false;
          node.video = job.images?.[0] || null;
          node.status = "done";
          node.error = "";
          this.saveBoard();
          this.renderMain();
          // 抽最后一帧给后面的段用
          if (node.video) {
            try {
              const frame = await req("/studio/frame", json({ file: node.video.filename, subfolder: node.video.subfolder || "", source: "output" }));
              node.tail = frame.file;
              this.saveBoard();
              this.inheritTail(node.id, node.tail);
              this.renderMain();
            } catch (e) {
              toast(`尾帧抽取失败：${e.message}`);
            }
          }
          return;
        }
        if (job.status === "failed" || job.status === "cancelled") {
          this.stopPoll();
          this.busy = false;
          node.status = "failed";
          node.error = job.error || "生成失败";
          this.saveBoard();
          this.renderMain();
        }
      } catch (e) {
        this.stopPoll();
        this.busy = false;
        const node = this.board.nodes.find((n) => n.id === nodeId);
        if (node) {
          node.status = "failed";
          node.error = String(e.message || e);
          this.saveBoard();
          this.renderMain();
        }
      }
    };
    tick();
    this.poller = setInterval(tick, 1500);
  }

  /* ======================= 共用 ======================= */

  draftSafe() {
    return this.draft();
  }

  /* ---------- 参考图（图片配方） ---------- */

  async pickRef() {
    if (!this.refInput) {
      const input = el("input", { type: "file", accept: "image/*" });
      input.style.display = "none";
      input.addEventListener("change", async () => {
        const file = input.files?.[0];
        input.value = "";
        if (file) await this.uploadRef(file);
      });
      document.body.append(input);
      this.refInput = input;
    }
    this.refInput.click();
  }

  bindDrop(zone, onFile) {
    if (!zone) return;
    zone.addEventListener("dragover", (e) => {
      if (!e.dataTransfer) return;
      e.preventDefault();
      e.stopPropagation();
      zone.classList.add("is-over");
    });
    zone.addEventListener("dragleave", () => zone.classList.remove("is-over"));
    zone.addEventListener("drop", async (e) => {
      e.preventDefault();
      e.stopPropagation();
      zone.classList.remove("is-over");
      const file = e.dataTransfer?.files?.[0];
      if (file) await onFile(file);
    });
  }

  async uploadRef(file) {
    if (!file.type.startsWith("image/")) return toast("只收图片");
    this.statusEl.textContent = "正在上传参考图…";
    try {
      const form = new FormData();
      form.append("file", file, file.name);
      const data = await req("/studio/upload", { method: "POST", body: form });
      this.refFile = data.file;
      this.refPreview = URL.createObjectURL(file);
      this.statusEl.textContent = "";
      this.renderMain();
    } catch (e) {
      this.statusEl.textContent = "";
      toast(`上传失败：${e.message}`);
    }
  }

  /* ---------- 生成（图片） ---------- */

  async run() {
    if (this.busy) return;
    const recipe = this.recipe;
    if (!recipe) return;
    const prompt = (this.promptEl?.value || "").trim();
    if (!prompt) return toast("先写一句提示词");

    const draft = this.draft();
    this.busy = true;
    this.runBtn.disabled = true;
    this.runBtn.textContent = "生成中…";
    this.progressEl.textContent = "提交中…";

    try {
      const job = await req(
        "/studio/run",
        json({
          recipe: recipe.id,
          prompt,
          width: draft.width,
          height: draft.height,
          steps: draft.steps,
          batch: draft.batch,
          seed: draft.seed === -1 ? 0 : draft.seed,
          ref: this.refFile || "",
          workbench: (store.stagedCards || []).map((c) => c.id),
          loras: draft.loras || [],
        })
      );
      this.job = job;
      this.resultEl?.replaceChildren();
      this.saveDraft({ prompt });
      this.watch(job.id);
    } catch (e) {
      this.busy = false;
      this.runBtn.disabled = false;
      this.runBtn.textContent = "生成";
      this.progressEl.textContent = "";
      this.showError(e.message);
    }
  }

  watch(jobId) {
    this.stopPoll();
    const started = Date.now();
    const tick = async () => {
      try {
        const job = await req(`/studio/job/${jobId}`);
        const secs = ((Date.now() - started) / 1000).toFixed(0);
        if (job.status === "done") {
          this.stopPoll();
          this.busy = false;
          this.runBtn.disabled = false;
          this.runBtn.textContent = "再生成一张";
          this.progressEl.textContent = `用时 ${job.elapsed} 秒`;
          this.job = job;
          this.renderResults(this.resultEl);
          return;
        }
        if (job.status === "failed" || job.status === "cancelled") {
          this.stopPoll();
          this.busy = false;
          this.runBtn.disabled = false;
          this.runBtn.textContent = "重新生成";
          this.progressEl.textContent = "";
          this.showError(job.error || "生成失败");
          return;
        }
        this.progressEl.textContent =
          `${job.stage || "生成中"} · ${secs} 秒` +
          (job.params?.steps ? ` · ${job.params.steps} 步` : "");
      } catch (e) {
        this.stopPoll();
        this.busy = false;
        this.runBtn.disabled = false;
        this.progressEl.textContent = "";
        this.showError(e.message);
      }
    };
    tick();
    this.poller = setInterval(tick, 1200);
  }

  stopPoll() {
    if (this.poller) clearInterval(this.poller);
    this.poller = null;
  }

  showError(message) {
    this.resultEl?.replaceChildren(
      el("div", { class: "cw-studio-error" }, [el("b", { text: "出错了" }), message])
    );
  }

  /* ---------- 结果（图片） ---------- */

  renderResults(host) {
    if (!host) return;
    const images = this.job?.images || [];
    if (!images.length) {
      host.replaceChildren();
      return;
    }
    const grid = el(
      "div",
      { class: "cw-studio-grid" },
      images.map((img) => {
        const url = viewUrl(img);
        return el("div", { class: "cw-studio-shot" }, [
          el("a", { href: url, target: "_blank", rel: "noreferrer" }, [
            el("img", { src: url, alt: "" }),
          ]),
          el("div", { class: "cw-studio-shot-bar" }, [
            el("button", {
              class: "cw-studio-small",
              text: "存成卡",
              onclick: () => this.saveAsCard(img),
            }),
            el("a", { class: "cw-studio-small", href: url, target: "_blank", text: "看大图" }),
          ]),
        ]);
      })
    );
    host.replaceChildren(
      el("div", { class: "cw-studio-section-title", text: `结果 · ${images.length} 张` }),
      grid
    );
  }

  async saveAsCard() {
    if (!this.job?.id) return;
    const name = prompt("给这张卡起个名字（以后提示词里 @ 它）", "工作室作品");
    if (!name) return;
    try {
      await req("/studio/save", json({ jobId: this.job.id, name: String(name) }));
      toast("已存进卡库");
      await store.load(true).catch(() => {});
    } catch (e) {
      toast(`保存失败：${e.message}`);
    }
  }
}

/* -------------------------------------------------------------------------
   入口
   ------------------------------------------------------------------------- */

let panel = null;

export function openStudio() {
  if (!panel) {
    panel = new StudioPanel();
    // 方便排查问题：控制台里 __cwStudio 能看到当前面板状态
    window.__cwStudio = panel;
  }
  panel.open();
}

export function isStudioOpen() {
  return !!panel && panel.isOpen;
}

/**
 * 侧边栏入口：没有节点、画布是空的也能打开工作室。
 * 这是「下载插件就能用」的关键 —— 不强迫用户先建节点。
 */
export function registerStudioSidebar() {
  const manager = app?.extensionManager;
  if (!manager?.registerSidebarTab) return;
  try {
    manager.registerSidebarTab({
      id: "summondeck-studio",
      icon: "pi pi-microchip-ai",
      title: "怪兽牌组",
      tooltip: "傻瓜模式：选模型 → 写一句 → 出图",
      type: "custom",
      render: (container) => {
        const node = el("div", { class: "cw-studio-sidebar" }, [
          el("b", { text: "怪兽牌组 · 工作室" }),
          el("p", {
            text:
              "选一个模型，写一句，直接出图。不用新建节点、不用连线。" +
              "想自己接线就把工作室关掉，用画布上的节点。",
          }),
          el("button", {
            class: "cw-btn-lg cw-primary",
            text: "打开工作室",
            onclick: () => openStudio(),
          }),
          el("small", {
            text: "模型会自动从硬盘上识别；刚下的模型点面板里的「重新扫描硬盘」就能认出来。",
          }),
        ]);
        container.append(node);
      },
    });
  } catch (e) {
    console.warn("[怪兽牌组] 侧边栏入口注册失败", e);
  }
}
