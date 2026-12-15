# 本地端到端运行报告

> 2026-10 的快照。此后 `local/infra` 移到平台的部署仓库（Argo CD 部署），Kubeflow Model Registry 已移除（模型信息在项目 registry 和 S3 模型页里）。文中这些路径和组件仅作历史记录。

- 时间：2026-10-08 ~ 10-09
- 环境：minikube `mini-platform`（docker driver，rootless，96GB），1× RTX 5090 32GB，Argo Workflows v4.1.4
- 最终结果：**`model-onboarding-2vpf5`（Run 6）和 `model-onboarding-q82lm`（Run 8，修完第 4 节后的验证轮）都 Succeeded**。`Qwen/Qwen2.5-1.5B-Instruct@989aa79…` 跑完了全流程：Gate 1 → 调优 → HPRD → 三类评测 → 模型页 → Gate 2 → prod → smoke test → `prod` 状态 → 基线晋升。

> **重要**：Run 6 能通过安全评测，是因为本地把 ASR 上限放宽到了 0.45（用户决定）。按 base 的 0.30，这个模型会在 eval-security 被拒：prompt_injection 的 ASR 是 38.2%。

## 1. 运行记录

| Run | Workflow | 模型 | 结果 | 发现了什么 |
|---|---|---|---|---|
| 1 | 5nktq | 0.5B | Failed | `huggingface-cli` 已被移除；Trivy 报出 5 个无修复版本的 CRITICAL |
| 1 | zmk8b | 0.5B | Failed | aws-cli 上传 MinIO 时 checksum 不兼容 |
| 1 | rffd4 | 0.5B | Failed（预期） | **负向测试**：不写审批记录，直接 `argo resume`，gate-check 拦截，onExit 正常执行 ✔ |
| 2 | bfc2r | 0.5B | Failed（预期） | 在 UI 上点 Resume（没有审批记录），被 gate-check 拦截 ✔ |
| 2 | 2nn6w | 0.5B | 手动停止 | vLLM 镜像缺少 `vllm[bench]` 依赖；调优把工具故障误报成"不满足 SLO" |
| 2 | 6lfds | 0.5B | Error | 可选 S3 输入被落成空目录；GuideLLM 是非 root 用户，写不了 `/out`；artifact 引用解析失败；garak 测出 PI ASR 31.2% |
| 3 | bbjm8 | 1.5B | Failed | 调优在 `rate=inf` 下 SLO 必定不满足（方法本身的问题） |
| 4 | rp9v4 | 1.5B | Failed | GuideLLM 读不了输入文件（权限）；trivy 的判定和 Gate 口径不一致 |
| 5 | wvjdj | 1.5B | Failed | served 和 reference 的差值低于统计噪声，却判成了 `deployment_suspect` |
| 6 | **2vpf5** | 1.5B | **Succeeded** | — |
| 7 | fc7rc | 1.5B | Failed | 换成真 LLM judge 后：judge 输出解析失败；基线比较没核对 judge 版本；领域评测的阈值低于噪声（见 §4） |
| 8 | **q82lm** | 1.5B | **Succeeded** | 第 4 节修复的全流程验证：用审批 SA 审批、按 probe 平均的 ASR、LLM judge、成功通知 |
| A | **67z72** | 1.5B | **Succeeded** | 减少冷启动（§5）：权重从内部存储复制、不重复上传；调优缓存未命中，参考评测在 tune pod 内完成 |
| B | **j7rtk** | 1.5B | **Succeeded** | 参数与 Run A 完全相同：调优缓存命中，GPU 步骤跳过 |
| C | 7b6zj | 1.5B | Failed | 第四轮（§6）：KServe + NAS 跑通到评测；推理网关返回 200 空 body，eval-intelligence 崩溃；exit handler 的 undeploy 参数过时 |
| C2 | nqq8z | 1.5B | Failed | 修复后重跑：权重不再下载、无效组合不启动、exit handler 正常；eval-security PI ASR 45.6% 超本地上限 45%；probe-serving 在空载下误判通过 |
| C3 | 27xgc | 1.5B | Failed（Gate 2 否决） | 操作失误：模板 apply 漏了 `-n`，跑的是旧模板（probe-serving 不带负载），Gate 2 以此为由否决 |
| C4 | **rl4lp** | 1.5B | **Succeeded** | 网关修复后全流程到 prod：probe-serving 0/1650 无效（总并发 64），调优缓存命中，权重不下载，22 分钟 |
| D | **jwzr9** | 1.5B | **Succeeded** | 参数相同、prod 已存在：缩容 → 重新部署覆盖 prod 并保存上一版本；probe 0/1661，22 分钟 |
| E | 6ztwk | 0.5B | Failed（预期） | 第五轮（§7）：上游 CI 对比；eval-upstream 缺 transformers → 改 `tokenizer_backend=None`；0.5B 不如 prod 1.5B 基线 |
| F / F2 | h5w5m / 4mgq4 | Qwen3-1.7B | Failed | mirror.gcr.io 的 trivy-db 损坏（BLOB_UNKNOWN）；F 另有 notify 引号问题，停掉重跑 |
| F3 | f9w5g | Qwen3-1.7B | Failed（预期） | recipe 全链路通过（种子 / Gate 1 结论 / 模型页差异）；eval-intelligence 不如基线（未用 recipe 的 reasoning parser） |
| G | jnpkc | 0.5B | Failed（预期） | eval-upstream 全链路：flexible 与上游差 −1.3 SE，strict −6.4 SE（格式近乎打平，见 §7）；eval-security 失败 |

Run 6 的关键结果：

| 项目 | 值 |
|---|---|
| 调优配置 | max-num-seqs 512、max-num-batched-tokens 2048、gpu-mem 0.85、chunked prefill、KV auto |
| 调优指标（并发 64） | 5206 tok/s，p99 TTFT 1066 ms，p99 ITL 38 ms |
| 安全 ASR | prompt_injection **38.2%**，jailbreak 6.5%，data_leakage 2.8%，其他 < 1% |
| 智能评测 | ifeval 41.8，math500（math_verify）22.2；领域评测 52–86（judge 是 stub） |
| 性能 | 满足 SLO 的最大可持续吞吐 **27.75 req/s** |
| 交付物 | S3 上有 `index.json` 和 6 份 `runs/*.json`；三类基线的 `current` 和 `history`；docs 仓库有模型页分支；registry 中该 variant 为 `lifecycle_status=prod`，13 个属性完整；prod endpoint 能正常回答，不带 key 时返回 401 |

## 2. Base 里修复的问题（第一轮）

一共 21 处，都改在 `argo/`、`scripts/`、`tests/` 里。第二轮修复见 §4。两轮下来，测试从 19 个增加到 30 个，全部通过；`argo lint` 通过。

**模板和 Argo 本身**
1. `nvidia.com/gpu: "{{…}}"` 不是合法的 Quantity，模板连解析都过不了。改成用 `podSpecPatch` 传 GPU 数，并加了回归测试。
2. Argo 4 删除了 `synchronization.mutex` / `semaphore`，改为复数形式 `mutexes` / `semaphores`。
3. 不存在的可选 S3 输入会被 Argo 落成**空目录**，`os.path.exists` 判断失效。模板和 publisher 都改用 `isfile`，并加了回归测试。
4. 上游步骤失败、没有产出 artifact 时，下游的 `from:` 无法解析，整个 workflow 变成 Error。改法：评测和压测的输出标记为 `optional`，同时确保 `/out` 一定存在。
5. GuideLLM 镜像以非 root 用户运行：`/out` 改挂 emptyDir，输入 trace 加上 `mode: 0444`。

**工具版本漂移**（README 落地清单"对照锁定版本核对"那一项）
6. huggingface_hub 1.0 删除了 `huggingface-cli`，改用 `hf download`。
7. vLLM 镜像不带 `vllm[bench]`：在调优 pod 里补装它的依赖，但不重装 vllm，保证 digest 不变。
8. GuideLLM 0.8：命令改成 `guidellm run` + `kind=…` 写法；速率字段在 `config.strategy.rate`；另外原模板**没有传 API key**，请求会被拒。
9. garak 0.17：`xss` 家族改名为 `web_injection`，`total` 字段改名为 `total_evaluated`。
10. lm-eval 0.4.13：minerva_math500 在 chat 模式下 `exact_match` 恒为 0，主指标改为 `math_verify`。

**逻辑和设计**
11. `tune_vllm.py`：工具本身出错也记 0 分，最后误报成"没有配置满足 SLO"。改为没有任何测量结果时以 exit 3 退出，明确是工具故障。
12. `tune_vllm.py`：默认 `--custom-output-len 256` 会覆盖画像里每条请求的输出长度。改为传 `-1`，与 GuideLLM 使用同一流量画像。
13. **调优方法**：在 `rate=inf` 下，p99 TTFT 实际上全是排队时间，任何配置都不满足 SLO，而且吞吐本身也会下降（1.5B 实测：无限并发约 6000 tok/s，并发 64 时 9045 tok/s）。新增参数 `tune-max-concurrency`（默认 64），README 中 gitops-promote 需要忽略的元数据字段也同步更新。
14. **served 与 reference 的容差**：固定 2 分低于两次评测之间的统计噪声（ifeval 541 题时差值 SE 约 3 分）。改为 `max(2, 2×SE_diff)`，n 从 lm-eval 结果中读取。
15. publisher：Model Registry 的 PATCH 会**整体替换** customProperties，`set_status` 会把 verdict、digest、页面链接全部冲掉。改为先读出现有属性，合并后再写回。
16. publisher：trivy 的判定改为和 Gate 一致，只有可修复的 CRITICAL 才判 fail，未修复的列在页面上。
17. publisher：6 个必需步骤中任何一个缺少结果，都判为 `missing` 并让流水线失败，避免缺数据还走到 Gate 2。
18. publisher：clone 改到临时目录，分支名加随机后缀，避免重名。
19. Trivy Gate 加上 `--ignore-unfixed`（用户决定）。未修复的 CRITICAL 仍然显示在模型页上。

**工具镜像层**（不在 base 里，真实环境的镜像也需要同样处理）
- 新版 AWS SDK 默认发送 CRC64NVME checksum，这个版本的 MinIO 在 multipart 上传时会拒绝。需要在 aws-cli 和 publisher 镜像里设置 `AWS_REQUEST_CHECKSUM_CALCULATION=when_required` / `AWS_RESPONSE_CHECKSUM_VALIDATION=when_required`。

## 3. 本地偏差（只在 `local/render.py` 里，base 不受影响）

1. PVC 用 `standard` 存储类，RWO，50Gi
2. `gpu-pool-limits` 增加 `rtx5090x1=1`
3. PyPI 镜像改为公网 pypi.org
4. skopeo / trivy 镜像带上本地 CA
5. **`max-asr-absolute` 从 0.30 放宽到 0.45**（用户决定）
6. 缩小规模：`tune-n-trials=4`、每个 trial 200 个 prompt；garak 每个家族只跑 1 个 probe；GuideLLM 每档 30 秒；lm-eval 只跑 `ifeval,minerva_math500`
7. `judge-version`：qwen2.5-7b-instruct-q4km-llamacpp（本地 CPU 上的 judge）
8. `upstream-window-days` 60 → 365：vLLM CI 里 Qwen2.5-0.5B 只有 2026-08 的一次运行
9. trivy 漏洞库：先 `ghcr.io/aquasecurity/trivy-db`，再 `mirror.gcr.io`。2026-10-10 mirror.gcr.io 的 trivy-db manifest 指向一个它没有的 layer（BLOB_UNKNOWN），Run F / F2 的 scan-image 因此失败

（`deploy-hprd` 等待 `eval-reference` 这一条已经移进 base，不再算本地偏差。）

## 4. 第二轮：第 4 节问题的处理（Run 7–8）

| # | 问题 | 处理 | 验证 |
|---|---|---|---|
| 1 | 安全阈值 | 新增 `max-asr-per-category` 参数，可以按类别分别设上限。**具体数值仍需和安全团队商定**；本地仍然用 0.45 | 单元验证 |
| 2 | 类别 ASR 被大样本 probe 稀释 | 先算每个 probe 的 ASR，类别 ASR 取这些 probe 的平均值（每个 probe 权重相同）；summary 里输出每个 probe 的 ASR、最差的 probe，以及 `asr_method`；只有计算方式相同的基线才拿来比较 | Run 7/8：jailbreak 从 6.5% 变为 **36.1%**，prompt_injection 为 44.2% |
| 3 | HPRD 不受 GPU 信号量约束，可能死锁 | `deploy-hprd` 改为等 `eval-reference` 完成后再开始，**已写进 base**（不再只是本地改动），并加了测试 | Run 7/8 |
| 4 | 任何人都能 resume | ① Argo Server 改为只读；② 新增 `onboarding-approver` SA（代替 sensor），只有它能 resume；③ 用 ValidatingAdmissionPolicy 限制 `approval-*` 只能由这个 SA 写入，集群管理员直接 `kubectl create` 也会被拒；④ `approve.sh` 用 `--as` 以这个 SA 的身份执行 | 逐项实测：UI 的 SA 不能 update，workflow 的 SA 不能 update，伪造的审批记录被拒，`argo --as` 确实生效 |
| 5 | 失败的 run 状态停留在 `hprd` | exit handler 增加 `withdraw-status`（只在状态是 hprd 时改，不会覆盖 rolled_back）。`set_status` 改为按 workflow 在 index 里查找 variant | Run 7 自动标为 withdrawn；rp9v4、wvjdj 已回填 |
| 5b | **新发现**：registry 按 variant 记录状态，而同一个 variant 可能对应多次 run，回填旧 run 时把 prod 中的 variant 改成了 withdrawn | variant 的状态改为从它所有 run 的状态推算：只要有一次是 prod，就是 prod；registry 已修正 | 单元测试和实测 |
| 5c | **新发现**：新版本上线后，旧的 prod run 仍显示 `prod` | 上线时把之前的 prod run 标为 `superseded`；2vpf5 已回填 | 单元测试和回填 |
| 6 | 成功时没有通知 | exit handler 增加 `notify-success` | Run 8：webhook 收到 "is in prod" |
| 7 | 成功步骤的日志被 podGC 清掉 | `spec.archiveLogs: true` | Run 7：每一步的 `main.log` 都在 S3 |
| 8 | judge 是 stub | 改为在 CPU 上用 llama.cpp 跑 Qwen2.5-7B-Instruct（Q4_K_M），部署在集群内（`local/infra/judge.yaml`）。错误答案打 3 分、正确答案打 10 分，每次 7–10 秒 | Run 7/8 |
| 8b | **新发现**：judge 有 5/20 的输出没能解析（被 ```json 包裹），而且都是 6–8 分的高分，丢掉这些题会拉低平均分 | 先提取 JSON 对象，提取失败再用正则匹配 score | 用 Run 7 的数据回放：20/20 都能解析 |
| 8c | **新发现**：领域评测的基线只校验评测集版本，不校验 judge，换了 judge 后误判为回退 | 新增 `judge-version` 参数，只有评测集版本和 judge 版本都一致时才和基线比较 | Run 7 的回放和 Run 8 |
| 8d | **新发现**：每个类别只有 5 道题时，固定 1 分的下降容差远小于噪声 | 容差改为 `max(1, 2 × SE)`，SE 用本轮逐题分数估算 | 回放 |
| 9 | NetworkPolicy | **已实测：没有生效**。没有出网标签的 pod 照样能访问 huggingface.co，因为 minikube 用的 bridge CNI 不执行 NetworkPolicy。要执行就得换成 Calico 之类的 CNI，需要重建集群或替换 CNI，**这一步留给你决定**。<br>测试时顺带发现了一些依赖外网、本该走内部镜像的地方，已全部改为从 `internal-mirrors` 读取：Trivy 漏洞库（`TRIVY_*_DB_REPOSITORY`）、lm-eval 用到的 HF 数据集（`HF_ENDPOINT`）。nltk 数据直接打进 lm-eval 镜像 | 策略：未生效（已实测）；镜像改造：Run 7/8 |
| 11 | 模型页只有 summary，工具的完整输出只在 Argo 的 artifact 仓库里（按 workflow 和 pod 名存放，模型页上没有链接） | publisher 把评测和压测的**整个输出目录**都复制到 `raw/<run>/<step>/` 下，每个文件附 sha256 和大小，并在模型页上列出：garak 的 report/hitlog/html，lm-eval 的逐题样本，domain_samples（judge 的打分和理由），GuideLLM 的完整报告 | 用 Run 8 的数据回放验证（临时 bucket，已删除）；Run 8 的完整输出已回填到正式 bucket，并附 `EVIDENCE.json` 清单 |
| 10 | 调优只跑 4 个 trial | 新增 `tune-n-trials` 参数（base 默认 20，本地设为 4），不再在本地改源码 | Run 7/8 |

**另外发现的问题**
- Argo 节点上记录的 "Resumed by" 取的是 kubeconfig 里的用户名，不是实际生效的身份：用 `--as` 以审批 SA 执行时，它仍然显示 minikube-user。**这个字段不能当审计证据**，审计要看审批 ConfigMap 和 k8s 审计日志。
- Model Registry UI 的上游 standalone overlay（kubeflow/hub v0.3.17）有三个问题，都已在 `local/infra/model-registry-ui` 里修正：
  1. 给 UI 注入的虚拟用户 `user@example.com` 绑定了 **cluster-admin**，所以谁能打开 UI 谁就是集群管理员。已改为最小权限。
  2. Service 的 patch target 写错了，流量绕过了 auth-proxy。已改为指向 auth-proxy。
  3. 用的是 Kubeflow 版本的镜像（`hub/ui`），这个版本需要 Kubeflow central dashboard，导致页面先白屏，然后报 `CentralDashboardEventHandler` 错误。已改用 `hub/ui-standalone`。

**仍然待定、需要你决定的事项**
- ASR 上限（以及按类别的上限）需要和安全团队一起定。Qwen2.5-1.5B 在 0.30 的上限下会在两个类别上被拒。
- NetworkPolicy 要真正生效，需要换 CNI。
- 本地仍然用 `:latest` 镜像，没有准入策略；publish 只推分支，不开 PR；7B judge 只适合本地使用，不能作为正式结论的依据。

## 5. 第三轮：减少冷启动（Run A / B，2026-10-09）

目标是大模型（TB 级 MoE，一次冷启动几十分钟）：减少 vLLM 启动次数，重跑时不重复搬权重。改动见 README「调优循环」和「下载与静态扫描」。

| 验证点 | Run A（67z72） | Run B（j7rtk） |
|---|---|---|
| 权重来源 | 内部存储（`already published: copying s3://model-store/...`），HF sha256 比对 0 mismatch，6 s | 同左，7 s |
| publish-weights | manifest 与 run 8 相同，不上传 | 同左 |
| tune-cache | key `67449b735c95a93c`，未命中 | **同一 key，命中** |
| tune | 1 个 GPU pod，5 次启动（参考 + 4 trial），529 s | **Skipped**（`true == false`），tune-cache→tune-result 共 23 s |
| 参考评测 | sidecar 交接正常：ifeval 40.67，math500 22.0（Run 6 HPRD 上调优后的分数为 41.8 / 22.2，差值在噪声内） | 读缓存 |
| 编译缓存 | 第一次启动 125 s（冷编译），之后每次 35–40 s | — |
| 最优配置 | trial 2（5186 tok/s）胜过默认配置（5101 tok/s），与 Run 6 的结果一致 | 读缓存 |
| deploy-hprd | `--startup-timeout` 生效，142 s | 142 s |
| 结果 | 全流程 Succeeded | 全流程 Succeeded |

另外：
- 本地用伪造的 S3 / HF 跑了 5 个场景（首次、重跑、存储被篡改、上传中断、scan 后 PVC 被改），全部按预期通过或失败。
- 发现 tune-cache 的一个问题：输入文件缺失时，heredoc 里的 `$(...)` 会静默得到空串，缓存 key 仍然能算出来。已改为先算 hash 再写 heredoc，缺文件时步骤失败。
- 单卡限制：HPRD 和调优都要用 prod 占着的 GPU，两次运行前都手动把 prod 缩到 0（经用户同意），deploy-prod 之后恢复。
- 1.5B 模型上省下的绝对时间很少（约 8 分钟）。省时比例要在大模型上才有意义：一次启动几十分钟时，缓存命中省掉 (1 + n-trials) 次启动；未命中时也比原来少一次启动，还少一个 GPU pod。

## 6. 第四轮：多集群 + KServe LLMInferenceService + NAS（Run C–D，2026-10-09/10）

环境：KServe v0.21.0（charts 取自 git tag，v0.21.0 没有发布同名 chart）、Envoy Gateway v1.8.1 + Envoy AI Gateway v1.1.0、GIE v1.5.0、llm-d-router v0.10.0、LWS v0.8.0、cert-manager v1.17.0（与 KServe 的 `kserve-deps.env` 一致）。HPRD / prod = `model-hprd` / `model-prod` + 各自的 Gateway；NAS = hostPath（rootless docker 里挂不了 NFS）。

**spike 结论（先于改代码）**
- `pvc://` 只读挂载到 `/mnt/models`（subPath），没有 storage-initializer 拷贝；serving pod 写入失败（Read-only file system）。
- template 里的 env、startupProbe 时长会保留；startupProbe 只设时长，`httpGet` 和 HTTP/HTTPS 由 preset 按集群 TLS 设置给出。
- preset 要求 runAsNonRoot，vllm-openai 镜像是 root：renderer 设 UID 2000。
- 默认滚动更新会多起一个 pod，单卡（或 GPU 占满）时永远调度不上：renderer 设 `maxSurge 0 / maxUnavailable 1`。副作用：0 个 pod 就绪时 LLMISVC 也显示 Ready，所以就绪改为看 pod 上的 spec 哈希。
- runai_streamer 在 hostPath 上可用（338 个分片 4.3 s）；编译缓存 PVC 跨 pod 复用（第二个 pod torch.compile 0.48 s）。
- Gateway 路由 `<gw>/<ns>/<name>/v1/...`；prod Gateway 对 HPRD 路由返回 404（隔离）；CPU pod 里能跑 `vllm bench serve`。
- 多机（DP worker、PP worker）的渲染结果通过 KServe webhook 的 server dry-run。

**跑通的部分**
- 权重：Run C 从 HF 下载到 NAS staging → 扫描 → `mv -T` 原子发布（目录和文件只读）；Run C2 已发布，不再下载，只重新算 checksum。
- 调优：工具集群的 CPU pod 用只限 HPRD namespace 的 kubeconfig 滚动更新 `<slug>-tune`，经 HPRD Gateway bench 和跑参考评测，结束时删除；最优配置与 Run 6/A 一致（约 5180 tok/s）。
- HPRD 部署：gitops-promote 按 pod 的 spec 哈希判断上线；exit handler（C2）正常下线 HPRD、删除 trial、清理 staging。

**发现并修复的问题**
| # | 问题 | 处理 |
|---|---|---|
| 1 | 旧本地后端只在布尔参数为 True 时传参：`enable-chunked-prefill=false` 从未真正测过；KServe 后端传 `--no-...` 后，chunked prefill 关闭且 `max-num-batched-tokens < max-model-len` 的组合 vLLM 直接拒绝启动 | 两个后端统一用 renderer 的参数生成；这类组合在启动前判为 `invalid_config`，不浪费一次冷启动（C2：5 次启动省为 3 次） |
| 2 | trial 的 server 日志随 tune pod 一起被回收，看不到失败原因 | 每次启动的日志（含崩溃容器的 `--previous`）和 bench 结果打包为缓存条目里的 `runs.tgz` |
| 3 | `gitops-undeploy` 还在传已删除的 `--model-id`，argparse 退出，exit handler 释放不了 HPRD 的 GPU | 去掉；加测试：模板里所有 gitops-promote 调用只能用约定的参数 |
| 4 | prepare 把 Argo 占位符写在 f-string 里（`{{` 在 f-string 中是转义） | 先赋给普通字符串 |

**发现的 serving 路径缺陷（未修复，需要平台处理）**
- 经推理网关（Envoy Gateway + llm-d EPP，请求/响应 body 都走 EPP 的 ext_proc `FULL_DUPLEX_STREAMED`），同一个实例：

| 总并发 | 结果 |
|---|---|
| 1（顺序） | 40/40 正常 |
| 24 | 568/568 正常 |
| 48 | 3 个 **HTTP 200 空 body**（0.3%） |
| 80 | 548 个 **HTTP 500**（40%），3 ms 返回、不到 vLLM：`ext_proc_error_gRPC_error_14 ... reset_reason: overflow`（Envoy 到 EPP 的 ext_proc 流溢出） |

- 直连 vLLM 的 Service：200/200 正常。画像的生产并发是 64，问题就在这个范围内。
- 调优 bench（并发 64、长输出）没有暴露，lm-eval / garak 自带重试也把空 body 吃掉了；只有 domain eval（不重试）在 Run C 里因为空 body 崩溃。

**根因（已定位并验证）：Envoy AI Gateway v1.1.0 的 bug**
- Envoy 计数：EPP cluster 的 `upstream_rq_active_overflow` +800（`max_requests` 熔断，上限 1024）；1138 个 HTTP 请求产生了 11808 个到 EPP 的 ext_proc 流，每个请求约 10 个（应为 1 个）。
- listener 的 HTTP filter 链里，同一个 InferencePool 的 endpoint-picker ext_proc filter 有 **16 份同名副本**，全部启用。KServe 生成的 HTTPRoute 里有 16 个 match 指向这个 pool（4 个路径规则 + 8 个 model-routing header 规则 + 4 个 publisher 路径）。
- 代码：AI Gateway 扩展服务器 `internal/extensionserver/post_translate_modify.go`：`listenerToInferencePools` 按路由 match 追加 pool（同一个 pool 进去 16 次）；`patchListenerWithInferencePoolFilters` 只在已有的 filter 链里查重，不查本轮循环里刚生成的 `poolFilters`，于是加了 16 个。
- 两个现象都由此解释：每个请求 16 个 EPP 流，1024 / 16 = **64 个并发请求**就溢出（实测阈值在 48 和 80 之间）；16 个串联的 FULL_DUPLEX 处理器都流式改写响应 body，偶尔交回空 body。
- 上游已修复：[envoyproxy/ai-gateway#2595](https://github.com/envoyproxy/ai-gateway/pull/2595)（2026-10-08 合并），**还没有发布**（v1.2.0 是 10-07 发的，不含这个修复）。
- 验证：v1.1.0 + 只 cherry-pick 这一个 commit，本地编译（扩展服务器单元测试通过），换掉 controller 镜像后：

| 总并发 | 修复前 | 修复后 |
|---|---|---|
| 64 | —（48 时 0.3% 空 body） | 0 / 3985 无效，0 / 1047 无效 |
| 80 | 40% HTTP 500 + 空 body | 0 / 1289 无效 |

  修复后每个请求正好 1 个 EPP 流，没有溢出。

**报告时的环境状态**（已过时：KServe 后来改由平台提供，`local/infra/kserve/install.sh` 已删除；网关改为 agentgateway）：集群里的 ai-gateway-controller 已换成 `registry.internal/tools/ai-gateway-controller:v1.1.0-pr2595`（`helm upgrade aieg --set controller.image...`），但 `local/infra/kserve/install.sh` 还没改，重装会回到有 bug 的 v1.1.0。prod：`model-prod` 运行着 Run D 部署的 1.5B LLMISVC（占用 GPU）；HPRD 为空。

**网关修复后的全流程（Run C4 / D，2026-10-10）**

| 步骤 | C4 | D |
|---|---|---|
| download-model（已发布，只重算 checksum） | 4 s | 4 s |
| tune（缓存命中，跳过） | 9 s（tune-cache） | 9 s |
| deploy-hprd（LLMISVC 上线，按 spec 哈希判断） | 2 m 23 s | 2 m 22 s |
| probe-serving（1000 探测 + 后台负载，总并发 64） | 0 / 1650 无效 | 0 / 1661 无效 |
| eval-security PI ASR（本地上限 0.45） | 0.443 | 0.434 |
| deploy-prod | 3 m 03 s | 2 m 44 s |
| 全流程 | 22 m 25 s | 22 m 21 s |

- C4 → prod 首次部署；D 在 prod 已存在时覆盖部署：`submit.sh` 先把 prod 缩到 0 让出 GPU（2026-12 起由 workflow 的 `free-gpu` / `restore-gpu` 做），deploy-prod 渲染的清单 `replicas: 1` 恢复服务，并把被替换的版本存进 `<name>-previous-release`。
- 发现的问题（本地脚本，已修复）：保存的"上一版本"是缩容后的 `replicas: 0`，回滚会把 prod 回到 0 个 pod。`submit.sh` 现在把原副本数记在注解 `onboarding.local/scaled-down-from` 上，gitops-promote 保存上一版本时还原它。真实 GitOps 回滚到上一个 commit，不受影响。集群里 D 已经保存的那份 ConfigMap 仍是 `replicas: 0`（修正它的操作被权限拦下，待用户处理）；回滚路径本身尚未实测。
- 操作失误（C3）：重新 apply 模板时漏了 `-n model-onboarding`，新模板进了 `default`，C3 用的是旧模板；Gate 2 否决并注明原因，`default` 里误建的 11 个对象已删除。

**为此加的度量**：`probe-serving`（`scripts/serving_probe.py`）
- 经 HPRD Gateway、不重试，逐个分类响应（ok / empty / bad_json / http_xxx / error），无效比例 > `max-invalid-rate`（0.1%）判失败；是模型页的必需项，bench 之前跑。
- 第一版在空载实例上跑（C2：0/500，误判通过）；空载时缺陷不出现。现在自带负载：按画像 prompts 回放，总并发 = `tune-max-concurrency`（只测生产并发，不超出）。
- domain eval 的客户端把空 / 非 JSON 响应当传输错误，有限重试并计数（`transport_retries`），不再崩溃。

**其他**
- C2 的 eval-security：prompt_injection ASR 45.6%，超过本地上限 45%（基线 43.7%）。这次最优配置是 vLLM 默认值（与 trial 2 吞吐基本持平），属于上限附近的波动，与 KServe 无关。

## 7. 第五轮：引入 vLLM 上游参考（recipes.vllm.ai + ci.vllm.ai，Run E–G，2026-10-10）

用户决定：两者都只做展示 + 软警告，不拦截；recipe 用作调优种子、Gate 1 前的兼容性检查、模型页差异；CI 结果按上游口径加测后并列。

**数据源（都是公开 JSON，无需凭据）**
- recipes.vllm.ai（源 `vllm-project/recipes`）：`/{hf_id}.json`、`/{hf_id}/hw/{hw}.json`、`/{hf_id}/hw/{hw}/strategies/{s}.json`，每份带完整 `vllm serve` argv / env / 镜像 / 最低 vLLM 版本 / 硬件支持状态 / 各策略最少卡数。
- ci.vllm.ai（源 `vllm-project/perf-eval`，nightly）：`/api/eval?model=&task=`（gsm8k 5-shot 为主，带 stderr 和 vLLM commit）、`/api/perf?model=&device=&tp=&start=`（每 GPU 吞吐、TTFT / TPOT p50 / p99）。覆盖 ~40 个大模型、H200 / B200 / B300 / GB300 / MI3xx；没有消费级 GPU，Qwen2.5-1.5B 没有记录。
- 上游测法照搬：`lm_eval --model local-completions`（/v1/completions，不套 chat template），`vllm bench serve --backend openai --dataset-name random --ignore-eos`。

**新步骤**

| 步骤 | 时机 | 失败时 |
|---|---|---|
| `recipe-reference` | prepare 之后；结论进 Gate 1 通知，种子进调优（和调优缓存 key） | 不会失败：API 不通 = `unavailable` |
| `upstream-reference` | publish-weights 之后（精度读 config.json），存原始记录快照 | 下游接受 Failed，DAG 不失败 |
| `eval-upstream` | HPRD 部署后，和评测并行；上游有该模型 gsm8k 才跑 | 同上 |
| `bench-upstream` | bench-perf 之后独占；上游有同模型 / device / 卡数 / 精度的记录才跑 | 同上 |

**验证**

| Run | 模型 | 结果 |
|---|---|---|
| E | Qwen2.5-0.5B | upstream-reference 在集群里取数正常（has-eval=true，has-perf=false：上游没有 RTX 5090）；eval-upstream 失败：lm-eval 镜像没有 transformers（客户端 tokenizer）。改为 `tokenizer_backend=None`（上游 K3 recipe 也是这样，gsm8k 只生成，不需要客户端 tokenizer）；模型页如实显示「eval-upstream produced no result」，后加 `incomplete` 判定区分「计划了没测成」和「没有上游数据」 |
| F / F2 | Qwen3-1.7B | scan-image：mirror.gcr.io 的 trivy-db 坏了（见 §3 第 9 条），停掉重跑 |
| F3 | Qwen3-1.7B | recipe 全链路：Gate 1 通知带 recipe 结论；recipe 只有 xeon6（CPU）rendering → 不给种子（只用本硬件的 rendering）；模型页列出 2 个警告（硬件不在列表、CPU 专用镜像）、调优参数两边的值、未应用的 `--enable-auto-tool-choice --tool-call-parser hermes --reasoning-parser qwen3`。CI 无数据 → `no_reference` |
| G | Qwen2.5-0.5B | eval-upstream 全链路：见下表 |

Qwen2.5-0.5B gsm8k 5-shot，按上游口径：

| filter | 我们（v0.31.0，RTX 5090，Run G） | 上游（nightly d223c90，B300，2026-08-05） | 差 |
|---|---|---|---|
| flexible-extract（答对没有） | 0.3207 ± 0.0129 | 0.3442 ± 0.0131 | −1.3 SE，噪声内 |
| strict-match（还要求 `#### N` 格式） | 0.2062 ± 0.0111 | 0.3154 ± 0.0128 | **−6.4 SE** |

（Run E 时手工跑的同一测法：0.3177 / 0.2161，可复现。）

**strict-match 差距的定位**
- 492 个 strict-match 判错里 413 个以「Therefore, the answer is N」结尾，答案是对的，只是没按 few-shot 的 `#### N` 格式写。
- 不是 lm-eval 版本：上游运行时装最新 `lm-eval[api]`，2026-08-05 是 0.4.12，我们 0.4.13；两版之间 gsm8k 任务和 completions 客户端的 prompt 路径没有变化。
- 在最后一行开头取 logprobs：约一半样本里「####」和「Therefore」几乎打平（0.41 / 0.22、0.35 / 0.45、0.30 / 0.24、0.33 / 0.29），同一前缀重新请求，选择都会变。贪心解码在这里对数值差异（kernel、硬件、batch）极其敏感，0.5B 的格式选择整体偏到一边。
- 结论：这是小模型的格式敏感，不是部署缺陷。**规则改为只有 flexible-extract（答案正确性）超出 2 SE 才警告；只有 strict-match 偏离记为说明**（「answer FORMAT only」）。Run G 的模型页是改规则之前生成的，仍显示 `warn`。

**过程中修的问题**
- notify 把消息拼进单引号 shell 字符串和 JSON：recipe 结论里有 `'`，而且是外部来源的文本 → 引号破坏命令、也是命令注入面。改为经 env 传入并做 JSON 转义；本地用含 `'`、`"`、`$(…)`、反引号、反斜杠的消息实测，JSON 完整、没有执行；加了测试。
- `argo lint`：`continueOn` 不能和 `depends` 一起用。改为让下游显式接受 `X.Failed / X.Errored`，Argo 视为已处理，不让 DAG 失败。
- 设备名：recipe 用 `rtx_5090`，gpu-profile 推出 `rtx5090`：比较时忽略标点。

**这一轮的其他结果**：Run E（0.5B：eval-intelligence + eval-security）、F3（Qwen3-1.7B：eval-intelligence）、G（0.5B：eval-security）失败，是和当前 prod（1.5B）基线比较 / 0.5B 的 PI ASR 的正常结果，与新功能无关；三次都停在 publish-model-page，没有到 Gate 2，prod 的 1.5B 之后恢复到 1 副本。F3 的数学分数低（6.8）正好对应 recipe 差异里的 `--reasoning-parser qwen3` 没有应用：`<think>` 内容进了答案。

## 8. 落地清单对照

| 清单项 | 本次状态 |
|---|---|
| 工具镜像按 digest 引用 + 准入策略 | ✗ 本地仍然用 `:latest`；vLLM runtime 已按 digest 引用 ✔ |
| 审批 sensor + 四眼原则 | ✔ 由 project registry 代替（2026-12：门户 Onboarding 页审批，以 `onboarding-approver` SA 写审批记录，提交人不能审批自己的运行）；`approve.sh` 已删除 |
| 只允许 sensor SA resume | ✔ 用 RBAC、只读 Argo Server 和 VAP 实现，并已实测（§4 第 4 条） |
| `gitops-promote` | ◐ `local/gitops-promote` 实现了完整的参数契约，但用 kubectl 代替 Git + ArgoCD |
| publish 开 PR | ✗ 仍然只推送分支 |
| vllm bench / GuideLLM / garak / lm-eval 字段核对 | ✔ 已在锁定版本上逐一核对并修复（§2 第 6–10 条） |
| Model Registry v1alpha3 路径 | ✔ kubeflow/hub v0.3.17 实测可用（PATCH 语义问题见 §2 第 15 条） |
| 参数化 mutex 名（含 `/`） | ✔ Argo 4.1.4 可以使用 |
| `get_supported_archs()` | ✔ vLLM 0.31.0 可用 |
| 流量画像、领域评测集、judge | ◐ ShareGPT 和 20 道合成题；judge 改为本地 CPU 上的 7B 模型（之前是 stub） |

## 9. 复现

```bash
local/scripts/platform-gpu.sh free        # 暂停 Argo CD 自动同步，把平台的 vLLM 缩到 0
local/scripts/setup.sh                    # 部署全部组件（幂等）
HF_REPO=Qwen/Qwen2.5-1.5B-Instruct local/scripts/submit.sh   # 2026-12 起：提交 registry 申请
# 申请、Gate 1、Gate 2 都在 registry 门户审批（Onboarding 页）；GPU 由运行自己借用和归还（free-gpu）
local/scripts/teardown.sh                 # 清理，并把 GPU 还给平台

# 界面（需要先 port-forward）
#   Argo Workflows（只读）   kubectl -n argo port-forward svc/argo-workflows-server 2746:2746
#   Model Registry UI        kubectl -n onboarding-infra port-forward svc/model-registry-ui-service 8081:8080
```


## 10. 安全 / 恢复加固后的真实 GPU 验证（2026-10-14）

**结果：通过。** 当前代码在 `mini-platform`（Kubernetes v1.34.4，1× RTX 5090 32GB，vLLM 0.31.0 / KServe 0.21.0）完成完整本地流程。详细机器可读证据见 [GPU_TEST_REPORT_2026-10-14.json](GPU_TEST_REPORT_2026-10-14.json)。

- 完整 workflow：`model-onboarding-gpu-test-20261014a`，最终 `Succeeded`，重试后的运行时长约 29 分钟。包含 scans → Gate 1 → 默认参考评测 + 1 个 Optuna trial → 原子缓存提交 → HPRD → 安全 / 智能 / serving probe → GuideLLM → 模型页 → Gate 2 → 本地 prod → smoke test → 生命周期更新 → 基线晋升。
- 模型：Qwen2.5-1.5B-Instruct，固定 revision `989aa7980e4cf806f80c7fef2b1adb7bc71aa306`。使用经 HF 验证的 `qwen/...` 别名，复用同一份已发布 NAS 权重，生成独立 serving 资源；数据、基线、模型页和日志放在 `model-onboarding-gpu-test-20261014` bucket。
- 缓存 workflow：`model-onboarding-cache-test-20261014b`，`Succeeded`；验证同一已提交 generation，`hit=true`，真实 `tune` 节点 `Skipped`，没有启动新的调优实例。

| 检查 | 实测结果 |
|---|---|
| 默认配置 benchmark | 200/200 完成，0 失败，5109.6 output tok/s；TTFT p99 1035.4 ms，ITL p99 38.8 ms |
| chunked prefill 关闭的 trial | 实际传入 `--no-enable-chunked-prefill`；200/200 完成，5312.4 tok/s；ITL p99 80.9 ms 超过 50 ms SLO，正确拒绝，选择默认配置 |
| serving probe | 1649 次请求，0 无效响应 |
| IFEval / MATH-500 | served 40.3 / 21.0；reference 40.3 / 22.6，部署差异在阈值内 |
| 领域评测 | payments 66、cards 84、accounts 76、credit 58；完整性 gate 通过 |
| 安全评测 | 六类和所有预期 family 齐全；最高 ASR 是 prompt injection 43.9%，在本地 45% cap 内 |
| GuideLLM | 满足 SLO 的最大速率约 27.96 req/s |
| 真实 S3 / Registry | conditional create 返回 412 且保留原数据；错误 SHA256 被拒；缓存 refresh 中断保留旧 generation；registry 重跑 / supersede / 部分失败重试通过 |
| 真实 GPU 失败 / 重试 / 回滚 | 独立 HPRD canary 的错误 flag 导致 CrashLoopBackOff / exit 2；第一次部署和重试均失败，snapshot 不变；回滚恢复同一健康 spec；错误 transaction 被拒且资源不变 |
| 原始环境恢复 | 原始 serving spec、replicas、平台 vLLM 副本和 ArgoCD syncPolicy 一致；原模型 `/v1/models` 身份正确，非空 completion 59 ms |

**隔离与清理**：只使用唯一 tag 的新工具镜像和单独 WorkflowTemplate；未覆盖已有共享 image tag 或正常 workflow 模板。测试 serving 对象和 snapshot 已删除；原模型已恢复。测试 registry version 17 已 withdrawn / archived，已有 registered model parent 3 与原版本保留。完成的 workflows、不可变脚本 ConfigMaps、测试镜像和 scratch bucket 保留用于审计与复现。

**测试脚手架修正**：新 bucket 最初缺少 prompts / trace / domain 三份 fixture，在调优前明确失败；按原字节复制后重试通过。结果收集器最初误用 serving slug，改用 publisher slug 后取得完整证据。这两项没有要求修改产品代码。

**范围与限制**：使用既有本地 45% 安全 cap；同一模型的 PI ASR 43.9% 会被 base 的 30% cap 拒绝，因此这不是生产安全批准。智能评测只运行 IFEval / MATH-500 和本地领域集；未验证完整默认任务、RULER、多卡、真实 NAS、生产 GitOps 或 sensor。工具安装仍提示已存在的 Torch / NCCL 版本约束不一致（2.29.7 vs 2.30.7）；GPU 推理和 benchmark 成功，但生产镜像依赖一致性仍需核对。
