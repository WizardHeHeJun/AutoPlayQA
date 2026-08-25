# tools/ — 离线工具线

运行时代码不得 import 本目录。

| 工具 | 用途 |
| --- | --- |
| `skill_installer.py` | 把本仓库入库的 `.claude` 技能资产按档位安装到其他仓库（含哈希审计） |
| `yolo_viewer/` | YOLO 标注/推理结果可视化查看器（见其目录内 README） |

---

## skill_installer.py — 技能分发安装器

**纯标准库、单文件**：目标机上裸 `python3` 就能跑，不依赖本项目 conda 环境与任何三方包。
资产按「技能名 / 命令名」在 `.claude/distribution.json` 里声明档位，**文件级信息安装时实扫目录得出**，清单不会因为加删文件而腐烂。

### 档位

| 档位 | 内容 | 一句话 |
| --- | --- | --- |
| `authoring` | skills: author-task · edit-task · live-record · explore-task | 任务编写线：从零写 / 改旧 / 观察录制 / 自探自录 |
| `babysit` | skills: babysit-run；commands: babysit | 看护跑含 agent 交接节点的长任务 |
| `qa-report` | skills: smoke-report；commands: smoke-report | findings 分诊成缺陷 + 生成固定版式报告 |
| `lint` | skills: project-lint | 项目语义 linter（PostToolUse 钩子 / 手动跑） |
| `full` | 以上全部（`includes` 组合） | 完整入库资产集 |

档位划分与描述以 `.claude/distribution.json` 为准；`skill_installer.py list` 输出的就是它。

### 四个子命令

```bash
<python> tools/skill_installer.py list

<python> tools/skill_installer.py install --target /path/to/other-repo --profile full \
    --python /usr/bin/python3

<python> tools/skill_installer.py verify --target /path/to/other-repo

<python> tools/skill_installer.py uninstall --target /path/to/other-repo --profile babysit
```

- `list` — 列档位与各档位资产，并**双向校验**清单与目录：清单声明了但目录里没有 → 警告；目录里有但没进任何档位 → 警告（`.claude/distribution.json` 的 `local_only` 里声明过的本机 harness 资产除外，它们按 `.gitignore` 白名单本就不入库）。
  在源仓库跑时还会**对照 `git ls-files .claude` 校验入库性**：档位里的资产没被 git 跟踪 → 警告「已配档位但未入库（gitignore 漏白名单？）」；`local_only` 资产反而被跟踪 → 警告「二选一」。git 不可用 / 非 git 仓库 / `.claude` 没有跟踪文件（分发出去的副本）时静默跳过该检查，不影响列表本身，也没有额外 CLI 参数。
- `install` — 复制到 `<target>/.claude/` 对应位置，并写安装清单 `<target>/.claude/skill-install-manifest.json`（来源 commit、安装时间、档位、逐文件相对路径 + SHA256，路径统一 POSIX 风格）。
  **目标已存在同名且内容不同的文件 → 默认整体拒绝、一个文件都不写**，列出冲突文件；确认要覆盖加 `--force`（原文件哈希记进清单 `overwrote` 字段留痕）。重复 install **合并**清单而不是盲目重写：同一文件被多个档位覆盖时 `profiles` 取并集，`installs` 追加一条历史。
- `verify` — 对照清单逐文件报 `ok` / `modified` / `missing`；有 modified/missing 时退出码 1。
- `uninstall` — 哈希匹配的删除，**用户改过的文件保留并列出**，已不存在的跳过；清掉变空的目录；全部卸载后删清单，部分卸载则更新它。带 `--profile` 时，仍被其他档位持有的文件只从该档位摘除、不删文件。

退出码：0 正常；1 verify 有偏差 / 无清单；2 安装冲突被拒或参数、路径错误。

### 与 `<python>` 占位符约定的关系

入库技能文档里的解释器一律写成占位符 `<python>`，不写任何一台机器的绝对路径。目前含占位符的文件：

- `.claude/commands/smoke-report.md`、`.claude/skills/smoke-report/SKILL.md`、`.claude/skills/project-lint/SKILL.md` —— 脚本只依赖标准库，任意 Python 3 均可。
- `.claude/skills/babysit-run/SKILL.md`、`.claude/skills/explore-task/SKILL.md` —— 命令 import 项目代码，**必须**用装好 `requirements.txt` 的项目环境解释器。

因此：

- 安装到**本框架的另一份 checkout** → `--python` 传项目环境解释器。
- 安装到**只用得上 qa-report / lint 的外部仓库** → `--python` 传任意 Python 3 即可。
- **不传 `--python`** → 占位符原样保留，由使用者按各技能「运行环境」小节自行判断（推荐做法，最可移植）。

替换只作用于文本文件（UTF-8 且不含 NUL 字节），二进制附件原样拷贝。清单里的 SHA256 按**写入后**的内容计算，所以 `verify` 在替换过占位符的安装上同样成立。

另注：技能文档里提到的 PostToolUse / SessionStart 钩子注册在本地 `.claude/settings.json`，**该文件不入库也不参与分发**；装到新仓库后钩子不会自动生效，需自行注册或用等价的手动命令。
