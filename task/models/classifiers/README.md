# 图像分类器模型库（`classifier` 识别通道 / MCP `classify_frame`）

这里放**训练好的图像分类模型**（`.onnx`），回答「**这一帧是什么**」——和目标检测（`yolo`，回答
「东西在哪」）、锚点定位（`ocr`/`template`）是不同的问题。典型用法是给一个**噪声大的初筛**做
**确定性二阶段确认**：外部视觉模型高召回筛出的可疑帧，先过这里的分类器再计入聚合，把「像是有
问题」变成一个可复算的 label + 概率。

**框架不自带任何分类模型**——和 YOLO 通道一样，`.onnx` 由接入方（被测应用所在的项目）训练并提供。

> **模型就位前整条通道是惰性的**：目录空着时 `ClassifierRegistry` 没有任何条目，`classifier`
> 识别节点恒为一次普通 miss（走 `on_timeout`），`classify_frame` 返回 `{ok: false, error}`——
> 和 `yolo` 通道「无模型不炸」同一契约。

## 为什么单独一个子目录（不是丢在 `task/models/` 根下）

`YoloRegistry` 会把 `task/models/*.onnx`（**非递归** glob）**按文件名全部注册成检测器**。分类器
丢在根下就会被它吞进去，出现在 `list_yolo_classes` / `detect_objects` 里变成一个永远检不出东西
的"检测器"（分类头的输出形状过不了 YOLO 的 `_postprocess`，只会静默返回空）。

用 manifest 里的 `kind` 字段区分**不行**：manifest 是**纯附加、永不阻断加载**的元数据（读不到只
记 warning），一旦让它决定"谁归谁"，一个 JSON 笔误就能让真检测器凭空消失、或让分类器被吞。
**目录边界由文件系统保证，不依赖任何文件写对**——所以选子目录。

模型路径必须在目录之外（历史遗留路径、或接入方自己构造的特化子类）时，`ClassifierRegistry`
的 `builtins=` 参数可以把现成实例直接注册进同一张表，不会开第二个 onnxruntime session；框架
自身不注册任何 builtin，**空注册表是合法且常见的状态**。

## 部署一个新分类器

1. 训练 + 导出（在外部 CUDA 环境做，本项目只推理、不带 PyTorch/ultralytics 运行时依赖）。
2. `.onnx` 放进本目录：`state_cls.onnx` → 注册名 **`state_cls`**（文件名 stem）。
3. 在 **`task/models/models.json`** 补一条（**硬约定：更新任意模型必须同步 manifest**），键是
   相对 `task/models/` 的 posix 路径：

   ```json
   "classifiers/state_cls.onnx": {
     "kind": "classifier",
     "version": "v1",
     "date": "2026-08-21",
     "notes": "异常画面二阶段确认器（yolov8n-cls，整帧 224）。数据源与正/负样本数、离线验证 acc / 误报率写在这里。",
     "classes": ["anomaly", "normal"],
     "input_size": 224,
     "training_ref": "git <commit>"
   }
   ```

   `kind` 是给人和工具看的**描述性**字段，不参与任何加载判断（判断靠目录）。
4. **重启 MCP server / CLI**：注册表在进程启动时建好（模型文件本身仍懒加载，注册表只记路径）。

## ONNX 输入输出契约

推理端 `perception/image_classifier.py` 按下面这套喂图，**训练侧必须一致**，否则模型在真机上看到
的是另一种取景，错得悄无声息：

| 项 | 约定 |
| --- | --- |
| 输入 | `[1, 3, H, W]` float32，**RGB**，`/255` 落在 `[0,1]`；**无 letterbox、无 mean/std**（ultralytics classify 默认 mean 0 / std 1） |
| H/W | 读 ONNX 自己的输入形状；是动态维时回退 `input_size`（默认 224） |
| 缩放 | 直接 squash-resize（BILINEAR）到 H×W，不保比例 |
| 裁剪 | 默认整帧。模型若训练在某个固定条带上，配 `classifiers.models.<名>.crop_top_frac`（保留下部 `1-frac`）；调用方传 `roi` 时 **roi 覆盖固定裁剪**（不叠加） |
| 输出 | N 路概率向量（**softmax 已在导出里做掉**），形状 `(N,)` 或 `(1, N)` |
| 类别名 | ONNX 元数据 `names`（ultralytics 会写）→ 其次 config `classes` → 再次退化成 `class_<id>` |

## 用法

- **MCP**：`classify_frame(model="state_cls", image_path="<monitor 帧路径>")` 判**已保存的那一帧**
  （二阶段确认的正确用法：事后重截屏拍到的是画面稳定后的样子）；不给 `image_path` 就现场截屏。
  返回 `{ok, model, label, confidence, scores, source, size, elapsed_ms, version/date/notes}`。
- **任务节点**：`{"type": "classifier", "model": "state_cls", "expected": "anomaly", "min_conf": 0.6}`。
  和 `scene` 一样是**整屏判定不产坐标**（`center` 恒 None），所以别配 `target: "recognized"`
  （task_lint W007 会拦）。天然可挂任务级 `watchdogs`（watchdog 转发任意识别 spec）。
- **config**（可选，`config.yaml`）：

  ```yaml
  classifiers:
    dir: task/models/classifiers      # 缺省即此
    models:
      state_cls:
        input_size: 224
        crop_top_frac: 0.0
        providers: ["DmlExecutionProvider", "CPUExecutionProvider"]
  ```

  不写配置也能用（丢进目录即生效）；`classifiers.models.<名>` 只用于**调参**或指向目录之外的路径。

## 约定

- 推理**默认走 CPU（onnxruntime）**，与 OCR/YOLO 一致，换机 clone 即跑、不碰 CUDA。**带回退链**：
  装不出来的 provider 逐个过滤并记 warning（不静默），列表末尾恒兜底 `CPUExecutionProvider`。
- 训练中间产物（`*.pt`、数据集、runs）留本机不入库；部署用 `.onnx` 随 manifest 条目一起入库。

> 本目录只放模型，不放代码。推理逻辑见 `perception/image_classifier.py`。
