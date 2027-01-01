/** 一个岗位此刻对本人是什么状态：报名按钮（PositionAction）显示哪一种、
 * 活动详情页的「可报名 / 仅候补 / 不可报名」筛选归哪一类，都从这里算。
 * 两处各写一套的话，按钮说能报、筛选却把它归进「不可报名」，志愿者会被弄糊涂。
 *
 * g 是岗位自带的场次（或一批统一分配），s 是岗位（统一分配时是「待分配」入口），
 * ctx 是活动详情页 provide('enrollCtx') 给出的那一份。
 *
 * 返回值：
 *   mine        本人报上、候补中或待确认的就是这条
 *   assigned    统一分配里的真实岗位，由负责人分配
 *   taken       同一批统一分配里已经报了别的
 *   queued      报名请求已发出，结果还没回来
 *   ineligible  不符合招募条件
 *   paused      报名暂停（含负责人正在调整安排）
 *   clash       和本活动已报的岗位撞上
 *   full        名额和候补都满了（不设候补的满员也算）
 *   enroll      有名额，可以直接选中
 *   waitlist    名额满、候补还有位，可以排候补
 *   closed      不在报名期：没开始、已截止、已开场、报名后筛选
 */
export function positionState(g, s, ctx) {
  const e = g.my_enrollment
  if (e && e.position_id === s.id) return 'mine'
  if (g.needs_assign && !s.is_placeholder) return 'assigned'
  if (e) return 'taken'
  if (ctx.queuedShift(g)) return 'queued'
  if (s.eligible === false) return 'ineligible'
  if (ctx.paused.value || g.enroll_paused || s.enroll_paused) return 'paused'
  if (!ctx.openFor(g)) return 'closed'
  if (g.my_clash) return 'clash'
  if (s.remaining > 0) return 'enroll'
  return s.waitlist_count < s.waitlist_quota ? 'waitlist' : 'full'
}

/** 筛选的三类：open 可报名、wait 仅候补、closed 不可报名；本人的是 mine，始终显示 */
export function positionKind(g, s, ctx) {
  const st = positionState(g, s, ctx)
  if (st === 'mine') return 'mine'
  if (st === 'enroll') return 'open'
  if (st === 'waitlist') return 'wait'
  // 排队中的按钮是灰的，但那是本人刚点过、结果马上回来，按点下去时的那一类算
  if (st === 'queued') return s.remaining > 0 ? 'open' : 'wait'
  return 'closed'
}
