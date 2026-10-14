# 05 · Git 推送配置说明

> 状态：**已配置完成，未提交**（由你自己执行提交）。
> 日期：2026-10-14

---

## 一、已配好的四件事

| 项 | 值 | 说明 |
|---|---|---|
| **分支名** | `main` | 已设为 `main` |
| **远端** | `origin` = `git@github.com:jiabinfeng-commit/tcl-product-kb.git` | **SSH 格式**，见下方第三节 |
| **`.gitignore`** | 排除 `data/`、`*.pdf`、venv、IDE、密钥 | 733MB → **260KB** |
| **目录占位** | `data/README.md` + 4 个 `.gitkeep` | 保留目录结构 |
| 远端仓库 | **空的**（无任何 ref） | 可直接 push，无需处理冲突 |
| 提交状态 | **无提交、无暂存** | 等你执行 |

---

## 二、你要执行的命令

```bash
cd ~/PycharmProjects/tcl-product-kb

# ① 暂存（会排除 data/ 下的数据，只收 48 个文件）
git add -A

# ② 先看一眼收进去的是什么（重要！确认没有大数据/密钥）
git status --short
git diff --cached --stat | tail -3     # 应显示约 48 files, 260KB

# ③ 提交
git commit -m "feat: TCL 产品知识平台 Step 1-3（骨架/数据/归一化）"

# ④ 推送
git push -u origin main
```

**预期**：推送 48 个文件、约 260KB。

---

## 三、⚠️ 为什么必须走 SSH（不要用 HTTPS 地址）

你的全局 git 配置里有这条镜像规则：

```
url.https://ghproxy.net/https://github.com/.insteadof  https://github.com/
```

这条规则的作用是：把 `https://github.com/...` 自动改写成 `https://ghproxy.net/https://github.com/...`，
让你在国内能顺利 `git clone`。

**但它对 push 也生效。** 实测证据：

```bash
$ git ls-remote --get-url https://github.com/jiabinfeng-commit/tcl-product-kb.git
https://ghproxy.net/https://github.com/jiabinfeng-commit/tcl-product-kb.git
     ↑ 你写的地址被改成了这个 —— 请求实际发给第三方镜像站
```

**而本仓库是 `Private`** —— 所以风险是双重的：

| 风险 | 后果 |
|---|---|
| **凭据泄露** | 你的 GitHub token 发给 ghproxy.net |
| **私有内容泄露** | 私有仓库的**代码内容**也会经过第三方 |

**✅ 正确做法：用 SSH 地址。**
`url.insteadOf` 只匹配 `https://github.com/` 开头，**不会改写 `git@github.com:` 这种 SCP 格式**。

所以已把 remote 配成 `git@github.com:jiabinfeng-commit/tcl-product-kb.git`——
`git push` 天然绕开镜像。

**如果哪天要走 HTTPS**（比如 SSH 出问题），正确姿势是**临时禁用 insteadOf**：

```bash
git -c url.https://github.com/.insteadOf= push https://github.com/jiabinfeng-commit/tcl-product-kb.git
```

> 更彻底的办法：把 clone 用的镜像规则收窄成只针对特定 host，
> 或改用 `git config --global url."git@github.com:".insteadOf "https://github.com/"`
> 让所有 github 地址自动走 SSH。（本次未改，因为你的 clone 依赖镜像。）

### 3.1 GitHub 新建仓库页面上的建议，哪些要照做

新建空仓库后 GitHub 会显示几段示例代码，**不能照抄**：

| 页面上的段落 | 要不要照做 |
|---|---|
| `Create a codespace` | ❌ 不需要 |
| `Add collaborators` | ❌ 不需要（私有仓库只有自己） |
| `Quick setup` → **`Set up in Desktop`** | ❌ 不需要 |
| `Quick setup` → `HTTPS` 那个地址 | 🔴 **绝对不要用**（会被 ghproxy 劫持，见上） |
| `Quick setup` → **`SSH`** tab 里的地址 | ✅ **用这个**（形如 `git@github.com:user/repo.git`） |
| `...or **create a new repository** on the command line` | ❌ **不要执行**——它假定你从零开始，还会在远端先造一个 README 提交 |
| `...or **push an existing repository**` | ✅ 思路对，但 `git remote add` 那行已经做过了，只需 `git push` |

---

## 四、为什么 `data/` 整个不入库

| 原因 | 数字 |
|---|---|
| **体积** | 733MB，单文件最大 **44MB**（说明书 PDF）。GitHub 单文件硬上限 100MB |
| **版权** | `data/raw/manuals/` 是 **TCL 官方说明书 PDF**，第三方内容不适合放公开仓库 |
| **可复现** | 全部能用 `scripts/` 里的脚本重新拉取，不需要版本管理 |

**入库体积对比：733MB → 260KB**（只留代码 + 配置 + 文档 + 目录占位）。

数据怎么重新生成，见 `data/README.md`。

---

## 五、踩到的一个 git 坑（记录一下）

初次写 `.gitignore` 用了：

```gitignore
data/**/*
!data/*/.gitkeep      # ← 不起作用
```

**结果 `.gitkeep` 没被收录。** 原因：

> git 规则：**父目录被排除时，无法用 `!` 重新包含其中的文件**。

改成"只排除内容、不排除目录"才行：

```gitignore
/data/raw/*
!/data/raw/.gitkeep    # ← 这样才生效
```

**可迁移的规则**：`.gitignore` 里想让某个子文件"例外"，
**排除规则必须用 `目录/*` 而不是 `目录/`**。

---

## 六、以后日常提交

```bash
cd ~/PycharmProjects/tcl-product-kb
git add -A
git commit -m "xxx"
git push
```

（已设 `-u origin main`，之后 `git push` 不用带参数。）
