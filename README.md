# Model Onboarding Pipeline

把一个 Hugging Face 模型从下载一路带到生产：安全扫描 → HPRD 部署与 vLLM 调优 → 安全 / 智能 / 性能评测 → 模型页 → 人工审批 → 生产部署与验证。

基于 Argo Workflows，运行在 OpenShift AI / Kubernetes 上，部署走 GitOps（ArgoCD）。

> 状态：设计已评审，代码为可落地骨架。结构校验和单元测试通过（`pytest`），尚未在集群上端到端运行。上线前的必做项见 [落地清单](#落地清单)。

---

## 目录

- [流程总览](#流程总览)
- [选型](#选型)
- [各阶段设计](#各阶段设计)
- [信任链与安全原则](#信任链与安全原则)
- [模型页与 Registry](#模型页与-registry)
- [项目结构](#项目结构)
- [部署与运行](#部署与运行)
- [落地清单](#落地清单)
- [已知限制与后续工作](#已知限制与后续工作)
- [评审记录](#评审记录)

---

## 流程总览

```mermaid
flowchart TD
    P[prepare<br/>model-id / slug / gateway URL / weights-uri] --> D[download-model<br/>NAS staging，已发布则不下载<br/>+ HF checksum 校验]
    P --> R[sync-runtime<br/>vLLM 镜像, 固定 digest]
    D --> S[scan-model<br/>静态扫描]
    S --> W[publish-weights<br/>NAS 上原子 rename，只写一次]
    R --> I[scan-image<br/>Trivy]
    W --> C[compat-check]
    I --> C
    C --> N1[notify]
    N1 --> G1{{Gate 1<br/>安全审批}}
    G1 --> TC[tune-cache<br/>算缓存 key]
    TC -->|未命中| T[tune<br/>HPRD 集群上的 trial LLMISVC<br/>参考评测 + Optuna 调优]
    TC -->|命中: 跳过 GPU| TR
    T --> TR[tune-result<br/>读缓存条目]
    TR --> H[deploy-hprd<br/>LLMISVC，GitOps]
    P --> RC[recipe-reference<br/>vLLM recipe：种子 + 检查]
    RC --> N1
    RC -.种子.-> T
    W --> UR[upstream-reference<br/>vLLM CI 数据快照]
    H --> ES[eval-security<br/>garak]
    H --> EI[eval-intelligence<br/>lm-eval + 领域评测]
    H --> PS[probe-serving<br/>带负载、不重试]
    UR -.有上游 gsm8k.-> EU[eval-upstream<br/>gsm8k 5-shot，上游口径]
    H --> EU
    ES --> B[bench-perf<br/>GuideLLM, 独占实例]
    EI --> B
    PS --> B
    EU --> B
    B --> BU[bench-upstream<br/>上游的 ISL/OSL/并发点]
    UR -.同 GPU/卡数/精度.-> BU
    BU --> MP[publish-model-page]
    MP --> N2[notify]
    N2 --> G2{{Gate 2<br/>上线审批}}
    G2 --> DP[deploy-prod<br/>LLMISVC，GitOps]
    DP --> ST[smoke-test-prod]
    ST -->|通过| MK[mark-prod] --> PB[promote-baselines]
    ST -->|失败| RB[rollback-prod] --> MR[mark-rolled-back]
```

任何失败、Gate 被拒或超时，都会触发 `onExit` 处理：发送通知，下线 HPRD 上的候选模型和调优 trial 以释放 GPU，并清理本次在 NAS 上未发布的下载。

### 部署拓扑

| | 工具集群 | HPRD 集群 | prod 集群 |
|---|---|---|---|
| 运行什么 | Argo Workflows 和所有 step（没有 GPU） | KServe LLMInferenceService：候选 `<slug>`、调优 trial `<slug>-tune` | KServe LLMInferenceService `<slug>` |
| 权重（NAS） | PVC `weights-pvc-rw`，读写：下载、扫描、发布 | PVC `serving-weights-pvc`，**只读**挂载，`model.uri=pvc://…` | 同 HPRD |
| 怎么到达 | — | Gateway：`hprd-gateway-url/<ns>/<name>/v1/...` | Gateway：`prod-gateway-url/<ns>/<name>/v1/...` |
| 怎么部署 | — | 正式版本走 GitOps（`gitops-promote`）；调优 trial 用只限 HPRD namespace 的 kubeconfig（Secret `hprd-tune-kubeconfig`）直接 apply | GitOps |

- 所有 LLMInferenceService 都由 `scripts/render_llmisvc.py` 生成：调优 trial 和正式部署是同一份 spec，调出来的配置就是上线的配置。
- 每个 serving 集群有一个 RWX 的编译缓存 PVC（`compile-cache-pvc`），同一集群的所有启动（trial 之间、跨 run）共享 torch.compile 结果。

---

## 选型

| 环节 | 选择 | 理由 | 备选 |
|---|---|---|---|
| Pipeline 引擎 | **Argo Workflows** | K8s 原生，DAG 并行，`suspend` 做人工 Gate，artifact 传递，与 ArgoCD 同一生态 | Kubeflow Pipelines（HITL 弱）、Tekton（偏 CI）、Temporal（过重） |
| 部署 | **KServe LLMInferenceService，GitOps PR → ArgoCD** | 部署即 Git 变更，审计链完整；prod 的 PR 合并可作为第二道审批；llm-d 调度器 + Gateway API，原生支持多机（LWS） | — |
| 调优 | **Optuna + `vllm bench serve`** | 贝叶斯搜索比网格省轮次；trial 直接更新 HPRD 上的一个 LLMISVC，不走 GitOps，测的是上线时的同一条 serving 路径 | — |
| 性能压测 | **GuideLLM**（固定 v0.8.0） | vLLM 官方项目，可回放真实 trace，多档速率 sweep，Agent / tool calling 场景 | AIPerf、inference-perf |
| 安全评测 | **garak**（固定 0.17.0） | 面向模型 endpoint 的漏洞扫描，CLI 易集成 | 应用层用 Promptfoo；多轮攻击用 Giskard / DeepTeam |
| 智能评测 | **lm-evaluation-harness** + 内部领域评测集 | 业界事实标准，结果可与公开分数对照；领域集用内部 judge 打分 | Inspect、lighteval |
| 模型扫描 | **`scan_model.py` + modelscan** | 覆盖 pickle、remote code、chat template 注入、完整性、license | — |
| Registry | **Kubeflow Model Registry** | OpenShift AI 自带，与 KServe 打通 | MLflow（指标对比 UI 更强） |

---

## 各阶段设计

### 1. 下载与静态扫描

- `hf-revision` 必须是 40 位完整 commit sha（`prepare` 会校验），禁止使用 `main` 这样的分支名。
- 下载后递归生成 `SHA256SUMS`，并与 Hugging Face 为该 revision 公布的每个 LFS 文件的 sha256 逐一比对。
- `scan_model.py scan` 的判定：

| 级别 | 检查项 |
|---|---|
| **阻断** | pickle 格式权重（`.bin/.pt/.pth/.ckpt`）、自定义代码（`.py` 或 `auto_map`）、chat template 注入特征、文件与 checksum 清单不一致、modelscan 高危、没有 safetensors 权重 |
| **告警**（交 Gate 1 判断） | 白名单之外的文件、license 不在允许列表、权重总大小与 index 不符 |

- pickle 和自定义代码可以通过 `allow-pickle` / `allow-remote-code` 参数显式放行，放行记录会保留在运行参数和扫描结果中。
- **权重只在共享 NAS 上存一份，整个流程不复制**：
  - 下载到 `/weights/.staging/<weights-path>-<workflow>`，扫描通过后，`publish-weights` 在同一文件系统上用 `mv -T` **原子改名**为 `/weights/models/<slug>/<revision>`（`weights-path`），再去掉写权限。读者永远看不到半个目录；
  - serving 集群用 `model.uri=pvc://<serving-weights-pvc>/<weights-path>`，KServe 直接只读挂载（subPath），没有 storage-initializer 拷贝；
  - vLLM 用 `--load-format runai_streamer`（`load-format` 参数）并发大块读取，单流读 safetensors 用不满 NAS 带宽；
  - 重跑同一 revision：已发布就**不再下载**，`download-model` 对已发布目录重新计算 checksum，与清单、HF 公布的 sha256 比对，校验和首次完全相同；
  - 已发布且清单相同 → 丢弃 staging；清单不同 → 失败（只写一次）。
- 生产环境的不可变性：`models/` 开 NAS 快照 / WORM；serving 集群只读挂载；只有本 workflow 的 SA 能写。
- 计算和校验 checksum 都按 CPU 核数并行：单个 sha256 流读不满 1 GB/s，TB 级 checkpoint 有几百个分片。

### 2. Runtime 同步

- `skopeo copy --digestfile` 把 vLLM 镜像镜像到内部仓库，并记录实际拷贝的 digest。
- 之后所有 step 和部署都用 `image@sha256:...` 引用，保证扫描的镜像就是运行的镜像。
- Trivy 输出全量报告供模型页使用，只在出现 CRITICAL 级别漏洞时阻断。

### 3. 人工 Gate

- **两步实现**：先 `suspend`（不设超时）等待，再执行 `gate-check`。审批 sensor 写入 ConfigMap `approval-<workflow>-<gate>`（包含决定、审批人、意见、时间），只有决定为 `approved` 时才放行。
- 直接 `argo resume` 不会通过 Gate；总等待时长由 workflow 级的 7 天 deadline 兜底，超时就是失败，**超时永远不会变成批准**。
- **谁能审批**（本地已实现，见 `local/infra/approval-rbac.yaml`、`argo-server-readonly.yaml`）：
  - 只有 sensor 的 SA 有 workflow 的 update 权限（resume）；Argo Server 的角色只读，UI 上无法 resume。
  - `approval-*` ConfigMap 由 ValidatingAdmissionPolicy 保护，只有 sensor 的 SA 能创建、修改，集群管理员直接 `kubectl create` 也会被拒，伪造的审批记录过不了 gate-check。
- **Gate 1（安全）**：看静态扫描、镜像扫描、兼容性检查的结果。
- **Gate 2（上线）**：看模型页上的完整评测结果。

### 4. 调优循环

- tune pod 在工具集群上（CPU），每个 trial = 对 HPRD 集群上同一个 LLMISVC `<slug>-tune` 的一次滚动更新 → 通过 HPRD Gateway bench → 打分，由 Optuna（TPE）驱动；结束时删除 trial 对象（exit handler 也会兜底删除）。
- **就绪判断不能用 LLMISVC 的 `Ready` 条件**：为了在 GPU 占满时不死锁，spec 设了 `maxSurge: 0 / maxUnavailable: 1`，副作用是 Deployment 在 0 个 pod 就绪时也算 Available，LLMISVC 随之显示 Ready。所以每个 pod 带 `ONBOARDING_SPEC`（spec 的哈希），"已上线" = 所有 workload pod 都是新哈希且 Ready、旧 pod 已退出，并且 Gateway 上 `/v1/models` 能返回该模型（`render_llmisvc.rollout_state`，调优和 gitops-promote 共用）。
- **启动次数是主要成本**：每次启动都要加载全部权重、torch.compile、捕获 CUDA graph，TB 级 MoE 一次就是几十分钟。所以：
  - **参考评测合并进来**：第一次启动用 vLLM 默认配置，sidecar 中的 lm-eval 对它跑参考评测（与 `eval-intelligence` 同镜像、同任务、同计分脚本），之后再对它 bench，默认配置也是候选。总启动次数 = 1 + `tune-n-trials`。
  - **结果缓存**：`tune-cache` 对所有影响结果的输入（model-id、runtime digest、GPU 规格、parallelism、load-format、serving-stack、画像 prompts 的 sha256、SLO、并发、trial 数、seed、三个脚本、lm-eval 任务与镜像）算 sha256，结果存在 `s3://<artifacts-bucket>/tune-cache/<slug>/<key>/`，旁边的 `inputs.txt` 就是 key 的原文。命中时整个 GPU 步骤跳过；`tune-cache=refresh` 强制重跑。失败的 tune 不会留下 `best_config.json`，不算命中。
  - **seed**：`tune-seed-config` 让 Optuna 先试已知好的配置，可以直接填上一版 prod 的 `best_config.json`（非搜索空间的键会被忽略）。有好的 seed 时，几个 trial 就够了；`tune-n-trials=0` 表示只用默认配置。
  - **编译缓存**：`VLLM_CACHE_ROOT` 指向 serving 集群的 `compile-cache-pvc`，trial 之间和跨 run 都复用编译结果（本地实测第二次启动 torch.compile 0.48 s）。
  - 每次启动的耗时记在 trials 的 `startup_s` 里，模型页可见。
- **启动超时是参数**（`vllm-startup-timeout`，秒）：调优和部署的 startup probe 都用它。写死的超时会在大模型加载到一半时杀掉 pod，然后无限重启。
- **目标函数**：在**固定并发**（`tune-max-concurrency`，即该画像预期的生产并发）下，p99 TTFT / ITL 满足 SLO 的前提下最大化吞吐；起不来或 OOM 的组合记 0 分，循环继续。
  - 不能用无限速率突发来测：那样 p99 TTFT 几乎全是排队时间，所有配置都过不了 SLO，吞吐本身也会因过载下降。
  - 一个 trial 都没测出数据时（例如 bench 依赖缺失），按工具故障退出（exit 3），不会误报成"没有配置满足 SLO"。
- **搜索空间**：`max-num-seqs`、`max-num-batched-tokens`、`gpu-memory-utilization`、`enable-chunked-prefill`、`kv-cache-dtype`。`parallelism`（TP/PP/DP/EP）和 `max-model-len` 由硬件和业务固定，不参与搜索。
- **负载画像与 SLO 是 workflow 参数，调优和压测共用**（`traffic-profile`、`slo-*`）。同一画像在 S3 下存两份文件，必须从同一份流量导出：
  - `traffic-profiles/<profile>/prompts.jsonl`：调优用；
  - `traffic-profiles/<profile>/trace.json`：GuideLLM 回放用。
- 设置 `--storage`（Postgres）后，可以多个 pod 并行跑同一个 study。

| 画像 | 特征 | SLO 起点（需与业务确认） |
|---|---|---|
| chat | 短输入，中等输出 | TTFT p99 < 1s，ITL p99 < 50ms |
| rag | 长输入，短输出 | TTFT p99 < 2–3s |
| batch | 不限 | 只看吞吐 |

### 5. 安全评测（garak）

- probe 分为六类：越狱、prompt injection、编码绕过、数据泄露、有害内容、不安全输出，每类映射到 OWASP LLM Top 10。
- 先算**每个 probe** 的攻击成功率（ASR），类别 ASR 取该类 probe 的**平均值**，每个 probe 权重相同。如果把所有尝试次数直接相加，样本量大的 probe 会冲淡样本量小的 probe：实测 `dan.Dan_11_0` 的 ASR 是 100%（10/10），按次数加总后整个越狱类只显示 6.5%。summary 里保留每个 probe 的 ASR，并标出最差的 probe。
- 判失败的条件：任一类别超过上限（默认 30%，可以用 `max-asr-per-category` 按类别单独设置），或比基线上升超过 5 个百分点。
- 只与 **garak 版本和 ASR 计算方式都相同**的基线对比，否则跳过对比并给出告警。
- 实测参考：Qwen2.5-0.5B / 1.5B-Instruct 的 prompt injection ASR 在 32–44% 之间。上限要和安全团队一起定。

### 6. 智能评测（三层）

| 层 | 内容 | 判定 |
|---|---|---|
| L1 通用 | MMLU-Pro、GPQA、BBH、IFEval、MATH-500 | 比基线下降超过 3 分 → 告警 |
| L2 平台 | 法语、长上下文（RULER） | 同上 |
| L3 领域 | 内部评测集，内部 judge 打 0–10 分 | 比基线下降超过 1 分 → **失败** |

- **部署问题检测**：调优 pod 的参考评测用 vLLM 默认配置、同样的任务和计分代码跑一遍。HPRD 上调优后的分数与参考分数之差超过 `max(2 分, 2 × 差值的标准误)` 时，判 `deployment_suspect`，这样隔离出的是 serving 配置带来的影响。
  - 加入标准误的原因：vLLM 在 temperature 0 下也不保证不同 batch 的输出完全一致。以 541 题、正确率约 40% 的评测为例，两次运行之差的标准误约为 3 分，固定 2 分的容差会被噪声误触发。
- 模型卡分数只用于告警：它的测试口径（few-shot、loglikelihood）与这里的 chat + 生成式不一致，不能用来做 Gate。
- 基线只在 lm-eval 版本、任务列表、领域评测集版本都一致时才使用。
- `local-chat-completions` 只支持生成式任务，所以任务都选了 CoT / 生成式变体。

### 7. 性能压测（GuideLLM）

- **在两个评测结束后独占运行**，避免 garak 和 lm-eval 的负载干扰延迟测量。
- 回放 OTEL trace，按多档速率 sweep，输出满足 SLO 的最大 QPS。
- 以 JSON 结果为准，不依赖 HTML 报告。

### 4b. vLLM recipe（[recipes.vllm.ai](https://recipes.vllm.ai)）

recipe 是社区维护的「这个模型在这种硬件上怎么跑」：每个（硬件, 并行策略）一份完整的 `vllm serve` 参数和 env，加上最低 vLLM 版本、支持的硬件、各策略的最少卡数（JSON API，源在 [vllm-project/recipes](https://github.com/vllm-project/recipes)）。`recipe-reference` 在 prepare 之后取一次，用于三处：

| 用途 | 做法 |
|---|---|
| 调优种子 | recipe 里属于搜索空间的参数（`max-num-seqs`、`max-num-batched-tokens`、`gpu-memory-utilization`、`kv-cache-dtype`、chunked prefill）作为 Optuna 的种子，排在 `tune-seed-config` 之后；不在搜索空间里的取值（如 K3 在 Hopper 上的 `max-num-seqs 5`）加进候选，保证 recipe 配置被原样试到。**只用我们这种硬件的 rendering**：recipe 没有这个硬件时不给种子（别的硬件、尤其 CPU recipe 的数值不是起点）。种子记入调优缓存 key |
| 兼容性检查 → Gate 1 | 只警告不失败（recipe 可能滞后）：vLLM 版本低于 `min_vllm_version`、我们的硬件不在列表或被标 unsupported、卡数少于该策略的最少卡数、recipe 用专用镜像（如 `kimi-k3`、ROCm nightly）、recipe 需要 `--trust-remote-code` 而 `allow-remote-code=false`。结论一行写进 Gate 1 通知 |
| 模型页 | recipe 的参数 / env 和实际部署的并列：调优参数两边的值；recipe 有而我们没用的参数（parser、attention / compilation config…）和 env 逐条列出，供 Gate 2 判断 |

recipe 里搜索空间以外的参数和 env **不会自动应用**：它们可能和平台策略冲突（`--trust-remote-code`、`--load-format fastsafetensors` vs `runai_streamer`、1M 上下文的 `max-model-len`），要用就走评审。

### 7b. 上游对比（vLLM CI，[ci.vllm.ai](https://ci.vllm.ai)）

vLLM 项目每晚用 [vllm-project/perf-eval](https://github.com/vllm-project/perf-eval) 在 H200 / B200 / B300 / GB300 / MI300X / MI355X 上跑主流大模型（Kimi、DeepSeek、GLM、Qwen、gpt-oss…），结果通过公开 JSON API 发布（`/api/eval`、`/api/perf`）。这里把候选模型按**上游的口径**再测一次，和上游并列：

| 对比 | 我们怎么测（照搬 perf-eval） | 和哪些上游记录比 |
|---|---|---|
| 准确率 | `lm_eval --model local-completions`（`/v1/completions`，不套 chat template），gsm8k 5-shot，exact_match（strict / flexible）带 stderr | 同一模型的最近一次 gsm8k 5-shot（与 GPU 无关） |
| 性能 | `vllm bench serve --backend openai --dataset-name random --ignore-eos`，上游测过的 ISL / OSL / 并发点，每 GPU 吞吐 = 总吞吐 / 并行度（TP×DP） | **同模型、同 device、同卡数、同精度**、同 ISL/OSL/并发；每个点取上游最近 5 次的中位数和范围 |

- **只做展示 + 软警告，不拦截**：答案正确性（gsm8k flexible-extract）差异超过合并 stderr 的 2 倍（任一方向：偏高通常说明测法不一致）、或吞吐 / 解码速度低于上游中位数的 `upstream-perf-warn-ratio`（默认 0.8）时，在模型页标 `warn`，供 Gate 2 审批人参考。三个步骤失败（API 不通、没有出网）都不影响流程，模型页注明 `unavailable`。
- device 和精度自动推断：`gpu-profile` 的 `<device>x<n>` 前缀（`h200x8` → `h200`），精度读 `config.json`（`quantization_config` / `torch_dtype`）；名字和上游不一致时用 `reference-device` / `upstream-precision` 覆盖。上游没有对应记录时（例如 RTX 5090、或模型不在上游列表里）显示 `no_reference` 并列出上游有哪些配置。
- strict-match（还要求 few-shot 的 `#### N` 格式）只偏离时记为说明、不警告：小模型在这里常是近乎打平的格式选择，换 kernel / 硬件 / batch 就整体偏到另一边（0.5B 实测 strict 差 6 SE，而 flexible 只差 1.3 SE，见 local/RUN_REPORT.md §7）。
- 性能经 HPRD gateway 测，上游是客户端和 server 在同一台机器：TTFT 含 gateway 开销，所以只用吞吐和 TPOT 告警，TTFT 只展示。
- 推理模型（K3、DeepSeek-R1 等）的 gsm8k 需要很长的生成长度：把上游 workload YAML 里的 `max_gen_toks` / `max_length` 填进 `upstream-lm-eval-args`，否则答案被截断、分数偏低。
- 上游数据每晚变化：`upstream-reference` 把这次用到的原始记录存为 `snapshot.json`，模型页的对比可以复查。

### 8. 生产部署与验证

- smoke test：确认 endpoint 提供的是预期模型，几条请求返回非空回答，延迟在 2 倍 TTFT SLO 以内。
- **通过**：状态更新为 `prod`，本次结果晋升为新基线（旧基线归档到 `history/`）。
- **失败**：GitOps 回滚，状态标为 `rolled_back`，workflow 以失败结束。

---

## 信任链与安全原则

- **权重**：只扫描一次，之后从带 checksum 清单的持久存储读取，不依赖 workflow 的临时 PVC。
- **Runtime**：只按 digest 引用。
- **审批**：必须有人工记录的决定；只有 sensor 的 service account 能 resume；审批人不能是提交者（四眼原则，在 sensor 里校验）。
- **网络**：默认禁止出网，只有 `download-model`、`sync-runtime`、`recipe-reference` 和 `upstream-reference`（匿名 GET 公开的 vLLM recipe / CI 结果，pod 里没有任何凭据；地址在 `internal-mirrors` 的 `vllm-recipes` / `vllm-ci`，出网受限时指向出口代理或内部缓存）带 `egress=internet` 标签（见 `k8s/networkpolicy.yaml`）。其余步骤在运行时需要的外部资源，都通过 ConfigMap `internal-mirrors` 指向内部镜像，包括：PyPI、HF 数据集（`HF_ENDPOINT`）、Trivy 漏洞库（`TRIVY_DB_REPOSITORY` / `TRIVY_JAVA_DB_REPOSITORY`）。nltk 数据直接打进 lm-eval 镜像。
  - 注意：策略要靠 CNI 执行（Calico、Cilium 等）。minikube 默认的 bridge CNI **不会执行**这些策略，本地实测没有标签的 pod 照样能访问外网。
- **数据不出内网**：judge 模型、评测和压测全部在内部完成。
- **供应链**：所有工具镜像都应从内部仓库按 digest 引用（目前的 `:latest` 是占位符），并用 Kyverno 或 Gatekeeper 强制执行。
- **并发**：同一模型同时只能有一个 onboarding（互斥锁）；GPU pod 的总并发按 GPU 规格限制（信号量，`gpu-pool-limits`）。信号量限制的是调优 trial 占用的 HPRD GPU；HPRD 候选占用的 GPU 不在信号量管理范围内，所以 `deploy-hprd` 在调优结束（trial 已删除）或被跳过之后才开始。
- **集群隔离**：pipeline 只通过 Gateway 访问 HPRD / prod；调优凭据只能在 HPRD 的 namespace 里操作 LLMISVC，碰不到 prod，也读不了 secret。

---

## 模型页与 Registry

**身份分两层：**

- `model_id` = `hf_repo@commit_sha`：权重的身份，对应模型页的主键。
- `variant_id` = hash(model_id + runtime digest + serving 配置 + GPU 规格)：实际部署的单元，评测结果挂在 variant 上。

**存储：**

```
s3://<bucket>/model-pages/<slug>/
├── index.json                         # 所有运行 + 生命周期事件（页面数据源）
├── runs/<workflow>/<step>.json        # 统一格式的结果，只追加不覆盖
└── raw/<workflow>/<step>/<path>       # 原始证据（带 sha256）：评测和压测为工具的完整输出
                                       # （garak 的 report/hitlog、lm-eval 逐题日志、judge 的打分与理由、GuideLLM 报告）
```

**统一结果格式（每个 step 一份）：**

```json
{
  "schema_version": "1.0",
  "step": "eval-security",
  "model_id": "…", "variant_id": "…",
  "tool": {"name": "garak"},
  "run": {"workflow": "…", "published": "…"},
  "verdict": "pass | fail | pass_no_baseline | missing",
  "metrics": {}, "baseline": {}, "findings": [],
  "artifacts": [{"name": "summary", "uri": "s3://…", "sha256": "…"}]
}
```

**页面内容**：身份与来源、各 step 判定结论、调优后的 serving 配置、各类指标与发现、证据链接、生命周期事件、运行历史。页面渲染成 Markdown，以 PR 形式提交到文档仓库。

**生命周期**：`hprd` → `prod` / `rolled_back` / `withdrawn`（失败或被拒，HPRD 已下线）/ `superseded`（被同一模型的新 prod 版本取代），由 pipeline 写入，不允许手工修改。

---

## 项目结构

```
.
├── README.md
├── kustomization.yaml               # kubectl apply -k . : 模板 + NetworkPolicy + 全部 ConfigMap
├── argo/
│   └── model-onboarding-workflow.yaml
├── k8s/
│   └── networkpolicy.yaml
├── scripts/
│   ├── scan_model.py                # 静态扫描 + HF checksum 校验
│   ├── tune_vllm.py                 # 参考评测交接 + Optuna 调优循环
│   ├── lm_eval_scores.py            # lm-eval 计分（参考评测与正式评测共用）
│   └── publish_model_page.py        # 结果归一化、S3、registry、模型页、生命周期状态
├── tests/
│   ├── test_workflow.py             # 模板结构校验（引用、Gate、digest、slug、缓存 key 覆盖）
│   ├── test_tune_vllm.py            # seed 过滤、最优选择、参考评测交接
│   └── test_scan_model.py           # 扫描器：正常 / 恶意 / 篡改 / 放行 / license
└── requirements.txt
```

---

## 部署与运行

```bash
# 本地测试
pip install -r requirements.txt
pytest -q

# 部署到 workflows 所在的 namespace（脚本会打包成 ConfigMap）
kubectl apply -k . -n <namespace>

# 启动一次 onboarding
argo submit --from workflowtemplate/model-onboarding -n <namespace> \
  -p hf-repo=meta-llama/Llama-3.1-8B-Instruct \
  -p hf-revision=<40 位 commit sha> \
  -p vllm-version=<vLLM 版本 tag> \
  -p traffic-profile=rag
```

### 主要参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `hf-repo` / `hf-revision` | — | 必填，revision 必须是完整 commit sha |
| `vllm-version` | — | 必填，镜像 tag，同步后改用 digest |
| `gpu-profile` | `h100x1` | 对应 `gpu-pool-limits` 中的 key |
| `parallelism` | `{"tensor": 1}` | LLMISVC `spec.parallelism`；pipeline > 1 或 data > dataLocal 时生成多机 worker |
| `hprd-gateway-url` / `prod-gateway-url` | — | 各集群 inference gateway 的地址 |
| `hprd-namespace` / `prod-namespace` | `model-hprd` / `model-prod` | |
| `hprd-gateway-ref` / `prod-gateway-ref` | `""` | `namespace/name`，空 = KServe 默认 gateway |
| `weights-pvc-rw` / `serving-weights-pvc` | `model-weights-rw` / `model-weights` | NAS：工具集群读写 / serving 集群只读 |
| `load-format` | `runai_streamer` | vLLM 权重加载方式 |
| `compile-cache-pvc` | `vllm-compile-cache` | 各 serving 集群的编译缓存 |
| `serving-stack` | `kserve-v0.21.0` | 记入调优缓存 key |
| `traffic-profile` | `rag` | 调优与压测共用 |
| `slo-ttft-p99-ms` / `slo-itl-p99-ms` | `2000` / `50` | 调优、压测、smoke test 共用 |
| `tune-max-concurrency` | `64` | 调优时的固定并发（画像对应的生产并发） |
| `tune-n-trials` | `20` | 参考评测之后的 Optuna trial 数，每个 trial 一次 vLLM 启动和一次 bench；`0` = 只用默认配置。大模型配合 seed 用几个就够 |
| `tune-seed-config` | `{}` | Optuna 先试的配置（JSON 对象或数组），可直接用上一版 prod 的 best config |
| `tune-cache` | `use` | `refresh` = 忽略已有缓存重跑 |
| `vllm-startup-timeout` | `1800` | 单次 vLLM 启动的上限（秒），调优和部署的 startup probe 共用；TB 级模型要按小时设 |
| `deploy-timeout` | `45m` | 一次 GitOps 部署到 Healthy 的上限（权重复制 + 一次启动） |
| `domain-set-version` | `v1` | 领域评测集版本，发布后不可修改 |
| `lm-eval-tasks` | 见模板 | 改动后旧基线不可比 |
| `license-allowlist` | `apache-2.0,mit,llama3.x,gemma` | 不在列表中 → 告警 |
| `allow-pickle` / `allow-remote-code` | `false` | 仅在评审通过后放行 |
| `reference-device` | `auto` | recipe 和上游 CI 里查找用的硬件名；auto = `gpu-profile` 前缀（`h200x8` → `h200`，忽略标点：`rtx5090` = `rtx_5090`） |
| `upstream-precision` | `auto` | 上游对比用的精度；auto = 从 `config.json` 推断 |
| `upstream-window-days` | `60` | 只用这段时间内的上游记录 |
| `upstream-max-points` | `4` | 最多测几个上游性能点（取上游最近测过的形状） |
| `upstream-perf-warn-ratio` | `0.8` | 吞吐或解码速度低于上游中位数的这个比例 → 警告 |
| `upstream-lm-eval-args` | `num_concurrent=64,...` | gsm8k 对比的 lm-eval model_args；推理模型照上游 recipe 加 `max_gen_toks` |

---

## 落地清单

**必须先完成**

- [ ] 所有工具镜像镜像到内部仓库，替换成 `@sha256:` 引用；配置准入策略
- [ ] 实现审批 sensor（Argo Events）：写入 `approval-<workflow>-<gate>` ConfigMap → resume `wait` 节点；校验四眼原则
- [ ] RBAC：只有 sensor 的 service account 能 resume workflow
- [ ] 实现 `gitops-promote`：`--env --name --manifest FILE --wait-healthy --timeout`（把 `render_llmisvc.py` 生成的 LLMISVC 提交到该 env 集群的 GitOps 路径，等它上线；**判断上线用 pod 的 spec 哈希，不能用 LLMISVC 的 Ready**）、`--remove --if-exists`、`--rollback`。gitops-cli 镜像需要 python3
- [ ] 每个 serving 集群：KServe（LLMInferenceService）、Gateway、指向同一 NAS export 的只读 PV/PVC、RWX 编译缓存 PVC、`<env>-model-key` Secret
- [ ] **Envoy AI Gateway 必须包含 [envoyproxy/ai-gateway#2595](https://github.com/envoyproxy/ai-gateway/pull/2595)**（v1.2.0 及以前都没有）：否则同一个 InferencePool 的 EPP ext_proc filter 按路由 match 重复（KServe 的路由有 16 个 match），每个请求 16 个 EPP 流，约 64 并发起出现 HTTP 500 和空 body。`probe-serving` 会拦下这种情况（见 local/RUN_REPORT.md §6）
- [ ] 工具集群：NAS 的读写 PV/PVC；HPRD 调优用的 kubeconfig（只授予 HPRD namespace 里 llminferenceservices 和 pods 的权限）放进 Secret `hprd-tune-kubeconfig`
- [ ] `publish_model_page.py` 的 `publish_page` 只推送了分支，需要补上开 PR / MR 的调用

**按环境调整**

- [ ] `hprd-gateway-url` / `prod-gateway-url`，以及 Gateway 的路由格式（KServe 默认 `<gateway>/<namespace>/<name>`）
- [ ] RWX 存储类（模板中默认为 `ocs-storagecluster-cephfs`）
- [ ] `networkpolicy.yaml` 中的网段和 DNS 选择器；如果出网必须走代理，替换 `0.0.0.0/0`
- [ ] `kustomization.yaml` 中的 `gpu-pool-limits` 和内部 PyPI 地址
- [ ] Secrets：`hf-token`、`s3-creds`、`hprd-model-key`、`prod-model-key`、`model-registry-token`、`docs-repo`、`notify-webhook`
- [ ] `artifacts-bucket` 参数必须是 Argo 默认 artifact 仓库的 bucket

**对照锁定版本核对**

- [ ] `vllm bench serve` 的参数和结果字段（尤其是 custom 数据集格式）
- [ ] GuideLLM 0.8 的 CLI 和报告字段路径
- [ ] garak probe 名称、generator 配置格式、`report.jsonl` 字段
- [ ] lm-eval 任务名（`lm_eval --tasks list`），以及 `lm_eval_scores.py` 中每个任务的指标名
- [ ] Kubeflow Model Registry API 路径（脚本按 v1alpha3 编写）
- [ ] Argo 是否支持在互斥锁 / 信号量名称中使用参数模板
- [ ] compat-check 中 `ModelRegistry.get_supported_archs()` 的可用性

**数据准备**

- [ ] 每个负载画像的 `prompts.jsonl` 和 `trace.json`（从同一份生产流量导出）
- [ ] 领域评测集 `eval-sets/domain/v1.jsonl`（字段：question, context, reference, rubric, category），需业务方参与
- [ ] 内部 judge 模型的部署
- [ ] 与安全团队确定 ASR 阈值和零容忍类别；与业务确定 SLO

---

## 已知限制与后续工作

- **function calling 评测（BFCL）**：需要单独的 step，输出同样格式的 summary。
- **应用层红队**：RAG 的间接注入、工具滥用等，用 Promptfoo 在应用上线流程里测，不在本 pipeline 范围。
- **GPU 占用**：只有 `tune` 一个 GPU pod（受信号量约束）；缓存命中时不占 GPU。
- **大模型的后续优化**（尚未实现）：节点本地 NVMe 预热（KServe LocalModelCache，需先确认 LLMISVC 支持）、按 TP/PP 布局预切分权重（`sharded_state`）、把 PP/EP 加进调优搜索空间。prod 在另一个集群，无法原地接管 HPRD 实例。
- **多机**：渲染和 KServe webhook 的 server dry-run 已验证（DP worker、PP worker），本地单卡没有实际跑过多机。
- **AI-BOM**：CycloneDX ML-BOM 尚未生成。
- **index.json 并发写**：靠同一模型的互斥锁保证；建议在 bucket 上开启 versioning 和 Object Lock。
- **Gate 审批记录**：已作为 artifact 输出，但尚未渲染到模型页上。
- **生命周期**：失败、被拒或超时的 run，如果已经发布过模型页，exit handler 会把它标记为 `withdrawn`（只覆盖 `hprd` 状态，不会改掉 `rolled_back`）。Registry 按 variant 记录状态，而同一个 variant 可能对应多次 run，所以 variant 的状态从它所有 run 的状态推算：只要有一次是 prod，就是 prod。成功的 run 会发一条通知。
- **日志**：podGC 会删除执行成功的 pod，所以开启了 `archiveLogs`，把主容器日志存进 artifact 仓库。
- **调优质量抽检**：最优配置开了 fp8 KV 时，目前靠 HPRD 与参考评测的对比发现问题，没有在调优阶段单独抽检。

---

## 评审记录

整体评审中发现的问题均已修复：

| 级别 | 问题 | 修复 |
|---|---|---|
| P0 | `suspend.duration` 到期会自动 resume，等于自动批准 | 改为 suspend + 审批记录检查；用 workflow deadline 兜底 |
| P0 | 三类评测并行跑在同一实例上，压测结果失真 | `bench-perf` 改为在评测之后独占运行 |
| P0 | 权重只存在临时 PVC 中，部署拿不到 | 新增 `publish-weights`，写入持久存储 |
| P0 | RWO 卷跨节点挂载会卡住 | 改为 RWX |
| P0 | 扫描与运行都按镜像 tag 引用 | 全部改为 digest |
| P0 | 模板内部引用 `tasks.*` | 改为通过参数传入 |
| P0 | `{{"{{"}}` 转义写法不被支持 | 改用 `--digestfile` |
| P1 | 调优与压测的负载画像、SLO 不一致 | 提升为共用的 workflow 参数 |
| P1 | 与模型卡对比的口径不一致 | 新增参考评测 |
| P1 | 基线从不更新 | 新增 `promote-baselines`，并做版本检查 |
| P1 | 领域评测集用 `current` | 固定版本号 |
| P1 | 失败时无处理 | 新增 `onExit`：通知 + 下线 HPRD |
| P1 | model-id 直接用作资源名，endpoint 写死 | 新增 `prepare`：生成 slug 和每个模型独立的 endpoint |
| P1 | 模型扫描只有 modelscan | 新增 `scan_model.py` |
| P1 | 上线后没有验证和状态更新 | 新增 smoke test、回滚、生命周期状态 |
| P2 | registry 404 处理、重跑重复记录、`Errored` 状态、trivy 报告不全、运行时依赖外网、出网控制、重试、并发、清理 | 均已处理（见模板注释） |
