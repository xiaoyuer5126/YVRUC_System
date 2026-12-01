# 点击测试（主要流程）

用真浏览器（Playwright + 机器上的 Chrome）在演示数据上把关键操作点一遍：报名、候补、
审批、签到……每一步检查结果对不对（弹窗出来了、提示对、状态变了），并且整个用例里
不能有一条 JS 报错（未捕获异常、`console.error`）。点下去才会出的错，页面自检
（`scripts/viewcheck.mjs`，只打开页面不点按钮）拦不住，靠这里拦。

## 怎么跑

CI 的「页面自检」作业里自动跑，在 viewcheck 之后，用同一个起好的栈和演示数据。失败时
报告（`e2e/report/`）和失败那一步的截图、trace（`e2e/results/`）打包进附件 viewcheck。

本机（栈已起好、刚导入过演示数据）：

```sh
docker compose --profile seed run --rm seed     # 流程会改数据，每次跑之前重导一遍
cd e2e && npm ci && CHROME=/usr/bin/google-chrome npx playwright test
npx playwright test tests/01-volunteer.spec.js -g 报名   # 只跑一条
```

## 现在覆盖的流程

| 文件 | 流程 | 用的演示数据 |
|---|---|---|
| `01-volunteer.spec.js` | 报名（含点「选中」弹出报名窗）、候补、退选、确认转正、签到 | 校运动会开幕式志愿服务 |
| `02-manage.spec.js` | 建活动 → 提审 → 审批；锁定名单；调岗；生成签到码 | 新建的活动；校园开放日；运动会；图书馆图书整理周 |
| `03-hours.spec.js` | 核准并提交时长审核 → 青协同意 → 外联确认 | 学院读书会志愿服务 |
| `04-claim-switch.spec.js` | 平台设置关掉「受理校外时长补登」，学生页登记按钮消失；再打开按钮回来（结束时恢复开启） | 任一资料齐全的学生 |

## 写新用例的约定

- **新做的功能顺手补一条**：按用户会怎么点来写，放进对应的文件或新建 `NN-名字.spec.js`。
- **从 `lib.js` 引 `test`**，用 `asUser(学号, 身份视角)` 打开页面：它登录、种好 cookie 和
  本地登录态，并在用例结束时断言这个页面没有 JS 报错。不要直接用 `@playwright/test` 的 `test`。
- **只点要测的那一步**，前置数据用 `api()` 直接调接口造（建岗位、排值班、开签到码）。
- **各用各的数据**：文件按名字顺序串行跑，同一个活动上的几条用例要用不同的岗位和人；
  人从名单接口现找（见 `01-volunteer.spec.js`），不写死学号。
- **断言用户看得到的东西**：按钮和弹窗按文字找（`getByRole('button', { name })`），提示条
  用 `toast()`；必要时再用接口核对数据。
- 时间用 `localTime(分钟)`：后端收不带时区的上海时间，CI 机器是 UTC。
