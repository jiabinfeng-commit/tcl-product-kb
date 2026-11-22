# DESIGN.md 设计参考库

本目录收录 [VoltAgent/awesome-design-md](https://github.com/VoltAgent/awesome-design-md)
的 84 份 `DESIGN.md`（MIT License，见 [LICENSE](LICENSE)），用于给 AI 编码代理提供
可执行的视觉规范：颜色、字体、间距、组件状态、响应式规则与正反例。

> 注意：它不是 Claude Code Skill，也没有 `SKILL.md`。它本质上是一组 Markdown
> 设计系统文档。本仓库在 `.claude/skills/design-md/` 额外放了一个同名包装 Skill，
> 方便在 Claude Code 里通过 `/design-md` 调用这套资料。

## 文件结构

```
docs/design-md/
├── README.md              # 本说明
├── LICENSE                # 上游 MIT 许可证
├── <brand>/DESIGN.md      # 单个品牌的设计系统（84 份）
└── ...
```

每份 `DESIGN.md` 由两部分组成：

1. **YAML frontmatter**：`colors`、`typography`、`spacing`、`rounded`、`components`
   等 token，正文通过 `{colors.primary}` 这样的占位符引用。
2. **正文**：Overview、Colors、Typography、Layout、Elevation、Shapes、Components、
   Do's and Don'ts、Responsive Behavior、Agent Prompt Guide。

## 怎么用

### 方式一：直接让 Claude Code 读

```
读 docs/design-md/dji/DESIGN.md，按它的设计语言重构 frontend 商城首页。
保留现有路由和接口，不要照搬 DJI 的 logo、图片和品牌名。
```

### 方式二：作为项目级 Skill 调用

本仓库已注册 `.claude/skills/design-md/SKILL.md`，在 Claude Code 中输入：

```
/design-md dji
```

或直接说「用 design-md 的 dji 方案重做商品详情页」。

### 方式三：复制到项目根目录

上游推荐做法是把选中的文件复制成项目根目录的 `DESIGN.md`：

```bash
cp docs/design-md/dji/DESIGN.md DESIGN.md
```

然后在 `CLAUDE.md` 里加一行「视觉改动遵循根目录 DESIGN.md」，后续所有 UI 任务
都会自动带上这份规范。缺点是同一时间只能指定一套风格。

## 本项目的推荐参考

星澜是虚构的高端家电品牌，商品以电视、空调、冰箱、洗衣机、显示器为主，优先看：

| 参考 | 适合借鉴的部分 |
|------|----------------|
| `dji` | 消费电子商城：白色画布、工程蓝单一行动色、商品卡片、选项卡、购买栏、参数表 |
| `apple` | 高端产品陈列：大留白、交替深浅产品区块、克制的单一蓝色 CTA、产品摄影优先 |
| `hp` | 家电/电脑零售：纯白画布、HP Electric Blue 信号色、几何无衬线字体、蓝色箭头装饰 |
| `mydealz` | 促销信息流：高密度白卡、折扣标签、投票胶囊，适合「限时优惠」模块 |
| `starbucks` | 暖色零售：奶油底、四层绿色体系，适合门店与会员模块 |

不建议整套照搬 `nike`、`ferrari`、`bugatti` 这类强运动/奢侈品牌风格：它们依赖
大幅摄影与极少 SKU，和 56 个 SKU 的家电目录不匹配。

## 使用边界

- 只借鉴公开可见的设计 token 与布局规则，不复制品牌 logo、商标、产品图和文案。
- 对外品牌仍是「星澜 XINGLAN」，型号仍是 `XL-*` 展示型号。
- 改 UI 不得破坏现有 API、路由、购物车/订单/售后流程；改完必须通过
  `npm --prefix frontend run build` 与 `bash scripts/check_all.sh`。

## 来源与许可

- 上游仓库：https://github.com/VoltAgent/awesome-design-md
- DESIGN.md 概念：Google Stitch，https://stitch.withgoogle.com/docs/design-md/overview/
- 许可：MIT，版权归 VoltAgent 及上游贡献者所有，许可证全文见 [LICENSE](LICENSE)。
