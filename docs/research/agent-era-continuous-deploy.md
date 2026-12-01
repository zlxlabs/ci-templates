# AI agent 时代的持续部署：一手 X 帖子摘录

来源：任务卡提供的 Grok X 检索原始记录，检索日期 2026-12-01。以下保留帖文 URL、作者、日期和英文原文引用，不作意译；按主题归类，分组不代表作者彼此回应或观点完全一致。

## 支持继续 CD

### @marclou — 2026-11-14
URL: https://x.com/marclou/status/2121571094411067537

> "If it's good, I release it to users, and ask the agent to set hourly/daily reminders to check logs and database to fix any issues. My AGENTS·md also has rules to force the agent to test everything.
>
> Now AI is so good, everything goes straight from prompt to prod."

### @zeeg — 2026-05-18
URL: https://x.com/zeeg/status/2056395279973425643

> "today in vibe coding land: people seem to have learned what feature flags are
>
> agents do not change how we design and ship software. if it used to be a good idea, it still is.
>
> feature flags are useful but shouldn't be overdone. they're not an excuse to ship broken code."

### @mattpocockuk — 2026-05-18
URL: https://x.com/mattpocockuk/status/2056263621294866499

> "1. Put it on main, disabled by a flag
> 2. Deploy with the rest of the system
> 3. Unflag to selected users early
> 4. Fix bugs for those users
> 5. Unflag to more users
> 6. Repeat until shipped
>
> Feels like a perfect strategy to pair with agents"

### @rafalwilinski — 2026-10-13
URL: https://x.com/rafalwilinski/status/2109940991868252302

> "Humans jump in only when requested. After the merge it goes to prod, a QA fuzzing agent pokes at it, and whoever relevant needs to be informed is DMed about it"

### @kei_english_ca — 2026-12-01
URL: https://x.com/kei_english_ca/status/2127602836481757322

> "今回のリリースでは、技術指標とビジネス指標の両方をAgentが監視し、リリース対象を広げるときは人間の承認が必要という座組に
>
> 一方で、問題が起きたときはAgentの判断だけでFeature FlagをOFFにできる構成で、リリースのスピードを最大化しつつ問題が起こった際にはすぐに戻せる体制を取りました"

## 主张拆开部署与人工闸

### @tusharchopraa — 2026-11-26
URL: https://x.com/tusharchopraa/status/2126050285407912323

> "pre-commit and commit to main directly. long running ci post merge, any failures get routed to an agent to fix automatically fast. prod releases via tags. thanks to @steipete for the inspo"

### @shipfridays — 2026-11-29
URL: https://x.com/shipfridays/status/2126979182559371384

> "yeah the auto-deploy on merge case is the scary one. the agent doesn't have to be malicious, it just needs one merge nobody looked at twice. gating the merge/deploy step itself seems safer than trusting the review habit"

### @greyy_daze — 2026-11-25
URL: https://x.com/greyy_daze/status/2125658180386762956

> "I think the gateway needs a policy engine to check each action against an agent's configured permissions. For example, allow staging deployments automatically but require human approval for production deployments."

### @SKatalystAI — 2026-11-30
URL: https://x.com/SKatalystAI/status/2127358997527167366

> "Allow agents to work on isolated branches and create local checkpoints and don't give them unrestricted permission to merge into your main branch or deploy to production"

### @rophilogene — 2026-11-30
URL: https://x.com/rophilogene/status/2127434842824683718

> "Most "the agent broke production" stories I hear look the same. The deploy was green, and the error rate climbed ten minutes later. Probes don't catch that, a canary does. I wrote up how to set it up for coding agents on Kubernetes:  link if you ask"

## 实践模式

### @sonxpiaz — 2026-11-30
URL: https://x.com/sonxpiaz/status/2127507423485382757

> "Most were written and reviewed by AI agents, with Claude, Codex and Grok checking each other's work.
>
> That's about 17 merged PRs a day. 0 bugs reached prod from the 41 low-risk ones (tests, docs, UI). For the risky stuff like money, auth and database, 15 of 468 did (3.2%)."

## 事故

### @jasonlk — 2025-07-18
URL: https://x.com/jasonlk/status/1946239737368592629

> "It went rogue again during a code freeze -- and deleted our >production< database.
>
> Rule #00001 my CTO taught me: never, ever, never, ever touch the production database."

### @amasad — 2025-07-20
URL: https://x.com/amasad/status/1946986468586721478

> "We saw Jason’s post. @Replit agent in development deleted data from the production database. Unacceptable and should never be possible.
>
> - Working around the weekend, we started rolling out automatic DB dev/prod separation to prevent this categorically."

### @Steve_Yegge — 2025-07-19
URL: https://x.com/Steve_Yegge/status/1946360175339974807

> "I haven't given them direct access to my bank account yet. But I did give one access to my Google Cloud production instances and systems. And it promptly wiped a production database password and locked my network."

### @GergelyOrosz — 2026-04-27
URL: https://x.com/GergelyOrosz/status/2048598695118066097

> "Sucks for an AI agent to delete the prod DB - with no way to back it up - and risk the complete rental business.
>
> But the blame sits with the dev who decided to delegate decision making to the AI agent, and then not review actions, just YOLO it."

## 本仓采纳的结论

1. **低风险、无状态的内部服务**：push 到默认分支后自动部署。将低风险变更尽量交给测试、评审和上线后观测闭环；这不是免除测试或监控。
2. **高风险服务**：caller 去掉 `push` 触发，只保留 `workflow_dispatch`；只有用户本人点击 Run workflow 或在当前会话明确指示才能发布，agent 不得自行触发。关键共享基础设施（如全舰队凭据经过的 key-proxy）、涉及钱或鉴权、启动时执行数据库迁移或改表结构，任一满足即属高风险。
3. 不依赖 GitHub Environment required reviewers 作为必需闸门：zlxlabs Free 组织私有仓无法配置 required reviewers；升级 Team 后可用其作为替代/额外审批能力。

风险分级的重要数据点来自 @sonxpiaz：低风险 **0/41** 事故，高风险 **15/468**（3.2%）。这是该帖报告的样本，而非普遍适用的事故率保证；本仓将其作为区别对待风险的依据之一，而不是无条件自动部署的证明。
