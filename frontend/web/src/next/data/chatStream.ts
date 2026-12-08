import type { ChefAnswer, StreamStage } from '../../types.ts'
import type { RecognizedItem } from './fridgeText.ts'

/**
 * /api/chat 的真实流式事件。
 *
 * 契约来源（实测）：api/routes/chat_route.py 的 event_generator
 *   1547  {'status':'working'}
 *   1579  {'heartbeat':{'elapsed':N}}       队列空闲时按 poll_timeout 重复
 *   1603  {'token':str}                     已由后端 _looks_like_control_json 过滤过一层
 *   1901  {'reset':True}                    护栏打回重生成：上一版正文作废，前后端同步丢弃
 *   1605  {'stage':str}
 *   1676  {'structuring':True}              正文说完了、正在整理卡片
 *   1677  {'answer':dict}                   整包结构化结果
 *   1681  {'image':{...}}                   图片补完，可能晚于 answer
 *   1686  {'image_failed':{...}}
 *   1691  {'error':str}
 *   1701  {'finish':True,'session_id','record_id'}
 *
 * 两条必须记住的时序事实：
 *   1) structuring 在 answer 之前；answer 到达 ≠ 整轮结束（图片线程最长还要约 25s）。
 *   2) answer_kind === 'candidates' 时后端刻意不推 answer —— 正文本身就是编号候选清单。
 *      见 chat_route.py:1612-1628。此时前端不该等卡片。
 */

export type ChatStreamEvent =
  | { kind: 'working' }
  | { kind: 'heartbeat'; elapsed: number }
  | { kind: 'stage'; stage: StreamStage }
  | { kind: 'token'; text: string }
  | { kind: 'structuring' }
  | { kind: 'answer'; answer: ChefAnswer }
  | { kind: 'image'; recordId?: number; turnId?: string; index: number; url: string; aiGenerated: boolean; note: string }
  | { kind: 'image_failed'; recordId?: number; turnId?: string; indexes: number[] }
  /** 护栏打回重生成：丢弃已累积的正文（控制事件，不是可展示内容，不要写提示语）。 */
  | { kind: 'reset' }
  | { kind: 'finish'; sessionId?: string; recordId?: number }
  | { kind: 'error'; message: string }

/** 与后端 _looks_like_control_json 同构的兜底：控制用的 JSON 片段不该当正文渲染。 */
function looksLikeControlJson(text: string): boolean {
  const t = text.trim()
  return (t.startsWith('{') && t.endsWith('}')) || (t.startsWith('[') && t.endsWith(']'))
}

export interface SendChatParams {
  sessionId: string
  message: string
  image?: File | null
  mode?: string
  wantImage?: boolean
  locationContext?: string | null
  /**
   * 拍照识别出的结构化食材清单（2026-10-22）。只在本轮携带——后端据此把
   * `ingredient_draft` 预置进 state，chef_think 会注入「只能基于这份清单」的
   * 硬约束（不许补清单外食材、素菜只能用清单里的蔬菜）。
   * 不传就退回靠自然语言读食材的老路，不会报错。
   */
  ingredients?: RecognizedItem[] | null
  /**
   * 「给这道菜配图 / 换一张图」专用：把这一轮钉到某条已存在的菜谱记录上。
   * 三项对应 /api/chat 的 Form 参数（api/routes/chat_route.py:941-943），
   * 后端按 record + index 找卡、不吃菜名相似度的亏；缺 recordId 就会退回按菜名找，
   * 所以要么三项一起给，要么一项都不给。
   */
  targetRecordId?: number
  targetRecipeIndex?: number
  targetDishName?: string
  /**
   * 本轮的 turn_id（2026-10-19）：随请求发给后端，取消时用同一个 id 才能落标。
   *
   * 为什么必须发：后端按 `_active_turn_key = session:turn_id` 记录本轮落点
   * （chat_route.py:1285 _remember_turn_record），取消接口再按同一 key 找回
   * 记录去 mark_message_cancelled / mark_message_image_cancelled。不发 turn_id
   * 的话 key 对不上 → 取消只断了本地流，后端记录永远挂在 __pending__，
   * 历史里这轮就永远显示「回答生成中」。旧前端传的是前端消息 id（从未随请求
   * 发出）——同 key 对不上，这是它一直没暴露的缺口，这里一次补正。
   */
  turnId?: string
  /**
   * 本餐用餐人（2026-10-15）：首屏选的那几位，原样送到后端去记账。
   *
   * 传 **JSON 数组字符串**（`["小美","我"]`）而不是逗号拼接——成员名字里可能带逗号，
   * 拼起来就没法还原了。后端 `chat_route.py::_parse_members` 对这个字段是宽容解析：
   * 缺失、坏 JSON、不是数组，一律当"这一顿没登记用餐人"，绝不猜。
   *
   * 缺省不发这个字段 ⇒ 后端收到空数组 ⇒ 不写 `members` 键 ⇒ 行为与改动前完全一致。
   */
  members?: string[]
}

type Envelope = Record<string, unknown>

export class ChatStreamError extends Error {
  readonly httpStatus: number | undefined
  constructor(message: string, httpStatus?: number) {
    super(message)
    this.name = 'ChatStreamError'
    this.httpStatus = httpStatus
  }
}

/**
 * SSE 事件序列校验（借鉴 ChatKit 的事件归一化设计）。
 *
 * 后端 chat_route.py 的 event_generator 有明确时序契约：
 *   working → token* → structuring → answer → image* → finish
 *   reset 可随时插入（护栏打回重生成）
 *
 * 以下异常序列以前静默通过，现在 console.warn 出来——不阻断流，
 * 但让"时序漂移"在开发期可见，而不是等用户看到重复正文才发现。
 *
 * ⚠️ 2026-12-08 修正：初版在 finish 分支里断言"没收到 answer 就是异常"。
 * 那是错的——本文件第 22 行就写着「answer_kind === 'candidates' 时后端**刻意**不推
 * answer」，候选清单轮（泛推荐）是**合法且最高频**的路径。初版会让每一轮候选清单
 * 都刷一条警告，等于给正常流程挂了个假告警，久而久之没人再看得进去真告警。
 * 该断言已删除：前端拿不到 answer_kind，无法把"候选轮"与"真的丢了 answer"
 * 区分开，所以这里不做判断。
 *
 * 只留三个**有读点**的状态（sawStructuring / sawReset 只写不读，已删）。
 */
interface SeqValidator {
  sawAnswer: boolean
  sawFinish: boolean
}

const seqWarn = (msg: string) => {
  // eslint-disable-next-line no-console
  console.warn(`[chatStream] 事件序列异常: ${msg}`)
}

function checkSeq(v: SeqValidator, event: ChatStreamEvent): void {
  switch (event.kind) {
    case 'structuring':
      if (v.sawAnswer) seqWarn('structuring 在 answer 之后到达——正常应先于 answer')
      break
    case 'answer':
      if (v.sawFinish) seqWarn('answer 在 finish 之后到达——流已结束又收到新 answer')
      v.sawAnswer = true
      break
    case 'finish':
      // 不检查「有没有 answer」：候选轮按契约本就不推 answer（见上）。
      v.sawFinish = true
      break
    case 'reset':
      // reset 清空之前的序列状态——第二版正文从头开始
      v.sawAnswer = false
      v.sawFinish = false
      break
    case 'token':
      if (v.sawAnswer) seqWarn('token 在 answer 之后到达——正文应在 answer 前流完')
      break
  }
}

/**
 * 消费一次 /api/chat。逐个 yield 事件，让调用方能边收边判断。
 * 抛出 ChatStreamError 表示这一轮失败（HTTP 非 2xx，或流里出现 error 事件）。
 */
export async function* streamChat(
  params: SendChatParams,
  signal?: AbortSignal,
): AsyncGenerator<ChatStreamEvent> {
  const body = new FormData()
  body.append('session_id', params.sessionId)
  body.append('message', params.message)
  // turn_id 与取消接口共用同一个 key（见 SendChatParams.turnId 注释）。
  if (params.turnId) body.append('turn_id', params.turnId)
  if (params.image) body.append('image', params.image)
  body.append('mode', params.mode ?? 'home')
  body.append('want_image', params.wantImage ? '1' : '0')
  if (params.locationContext) body.append('location_context', params.locationContext)
  // 食材清单只在本轮携带（见 SendChatParams.ingredients 注释）。空数组不发——
  // 发了等于告诉后端「我确认过没有食材」，那是另一种结论。
  if (params.ingredients && params.ingredients.length > 0) {
    body.append('ingredients', JSON.stringify(params.ingredients))
  }
  // 图片轮的三件套（缺哪项都退回按菜名找 → 钉不住就不该发这一轮，见调用处）。
  if (typeof params.targetRecordId === 'number') body.append('target_record_id', String(params.targetRecordId))
  if (typeof params.targetRecipeIndex === 'number') body.append('target_recipe_index', String(params.targetRecipeIndex))
  if (params.targetDishName) body.append('target_dish_name', params.targetDishName)
  // 本餐用餐人：**只在真选了人时才发**。空数组不发这个字段，后端就收不到、
  // 也就不写 `members` 键——「一个都不选」因此天然走"这一顿不登记用餐人"那条路，
  // 不需要前端另发一个"我故意没选"的信号（发了反而多一个可能与真实选择不同步的状态）。
  if (params.members && params.members.length > 0) {
    body.append('members', JSON.stringify(params.members))
  }

  let resp: Response
  try {
    resp = await fetch('/api/chat', { method: 'POST', body, signal })
  } catch (err) {
    if (signal?.aborted) return
    throw new ChatStreamError(`请求没有发出去：${err instanceof Error ? err.message : String(err)}`)
  }

  // 失败必须在流开始之前就判掉：SSE 一旦 200 打开，后面就没法用状态码区分成败了。
  if (!resp.ok) {
    throw new ChatStreamError(await readErrorText(resp), resp.status)
  }
  if (!resp.body) {
    throw new ChatStreamError('后端没有返回流式响应', resp.status)
  }

  const reader = resp.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  const seq: SeqValidator = { sawAnswer: false, sawFinish: false }

  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })

    let boundary: number
    while ((boundary = buffer.indexOf('\n\n')) >= 0) {
      const frame = buffer.slice(0, boundary)
      buffer = buffer.slice(boundary + 2)
      const line = frame.replace(/^data:\s?/, '').trim()
      if (!line) continue

      let envelope: Envelope
      try {
        envelope = JSON.parse(line) as Envelope
      } catch {
        // 半截帧不该让整轮崩掉：丢掉继续读。
        continue
      }

      const event = toEvent(envelope)
      if (event === null) continue
      if (event.kind === 'error') throw new ChatStreamError(event.message)
      checkSeq(seq, event)
      yield event
    }
  }
}

function toEvent(envelope: Envelope): ChatStreamEvent | null {
  if (envelope.working || envelope.status === 'working') return { kind: 'working' }

  if (envelope.heartbeat != null) {
    const hb = envelope.heartbeat as { elapsed?: number }
    return { kind: 'heartbeat', elapsed: Number(hb?.elapsed ?? 0) }
  }

  if (envelope.image != null) {
    const img = envelope.image as {
      record_id?: number
      turn_id?: string
      index: number
      url: string
      ai_generated: boolean
      note?: string
    }
    return {
      kind: 'image',
      recordId: img.record_id,
      turnId: img.turn_id,
      index: img.index,
      url: img.url,
      aiGenerated: Boolean(img.ai_generated),
      // note 跟着图走（后端与落库同一份：真图空串、AI 图那句固定说明）。
      // 贴回卡片时连图注一起写，前端不自己推——推出来的会与刷新后的存档漂移。
      note: img.note ?? '',
    }
  }

  if (envelope.image_failed != null) {
    const f = envelope.image_failed as { record_id?: number; turn_id?: string; indexes: number[] }
    return { kind: 'image_failed', recordId: f.record_id, turnId: f.turn_id, indexes: f.indexes ?? [] }
  }

  // 护栏打回重生成：后端此刻清空了它自己的累积缓冲，前端必须同步丢弃已渲染正文，
  // 否则第二版首尾拼在第一版后面（同一道菜讲两遍）。必须排在 token 判断之前。
  if (envelope.reset) return { kind: 'reset' }

  if (typeof envelope.token === 'string') {
    // 后端已过滤一层，这里再兜一层：宁可少渲染一行，也不把控制 JSON 画到正文里。
    if (looksLikeControlJson(envelope.token)) return null
    return { kind: 'token', text: envelope.token }
  }

  if (envelope.structuring) return { kind: 'structuring' }

  if (envelope.answer != null) {
    return { kind: 'answer', answer: envelope.answer as ChefAnswer }
  }

  if (typeof envelope.stage === 'string') {
    return { kind: 'stage', stage: envelope.stage as StreamStage }
  }

  if (envelope.finish) {
    return {
      kind: 'finish',
      sessionId: typeof envelope.session_id === 'string' ? envelope.session_id : undefined,
      recordId: typeof envelope.record_id === 'number' ? envelope.record_id : undefined,
    }
  }

  if (envelope.error) return { kind: 'error', message: String(envelope.error) }

  return null
}

async function readErrorText(resp: Response): Promise<string> {
  const fallback = `HTTP ${resp.status}`
  try {
    const text = (await resp.text()).trim()
    if (!text) return fallback
    try {
      const parsed = JSON.parse(text) as { detail?: unknown; message?: unknown; error?: unknown }
      const detail = parsed.detail ?? parsed.message ?? parsed.error
      if (typeof detail === 'string' && detail) return detail
    } catch {
      // 不是 JSON，原样返回
    }
    return text.slice(0, 300)
  } catch {
    return fallback
  }
}



