/**
 * 周排餐计划（借鉴 Mealie 的拖拽式周历 + 购物清单自动汇总）。
 *
 * 功能：
 *   1 七天 × 三餐的网格（早/午/晚 × 周一到周日）
 *   2 左侧"可排菜品"列表，HTML5 拖拽到网格槽位
 *   3 槽位里的菜可点击移除
 *   4 自动汇总购物清单（按菜品名去重计数）
 *   5 localStorage 持久化，刷新不丢
 *
 * 零依赖：HTML5 Drag and Drop API，不引第三方库。
 * 数据来源：本周常做的菜（WeeklyView 的 view.dishes），不编造新菜。
 */
import { useCallback, useEffect, useState } from 'react'

const DAYS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
const MEALS = ['早餐', '午餐', '晚餐'] as const
type MealSlot = (typeof MEALS)[number]

interface PlannedDish {
  dish: string
  day: number
  meal: MealSlot
}

const STORAGE_KEY = 'dsh.weekly.planner'

/** meal 是否属于三餐之一。loadPlanned 用它挡掉 localStorage 里的脏数据。 */
function isMealSlot(v: unknown): v is MealSlot {
  return typeof v === 'string' && (MEALS as readonly string[]).includes(v)
}

/**
 * 从 localStorage 读已排菜品。坏数据一律当空——不猜、不崩。
 *
 * 校验的不只是字段类型，还有**取值范围**：day 必须是 0..6 的整数、meal 必须是
 * 三餐之一。否则手改过 localStorage 或旧版本遗留的脏数据会渲染成"空槽位里
 * 什么都没有、也删不掉"的幽灵条目——它不在任何格子里，所以连移除按钮都点不到。
 */
function loadPlanned(): PlannedDish[] {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (!raw) return []
    const arr: unknown = JSON.parse(raw)
    if (!Array.isArray(arr)) return []
    return arr.filter(
      (x): x is PlannedDish =>
        x != null &&
        typeof x === 'object' &&
        typeof (x as PlannedDish).dish === 'string' &&
        (x as PlannedDish).dish.trim() !== '' &&
        typeof (x as PlannedDish).day === 'number' &&
        Number.isInteger((x as PlannedDish).day) &&
        (x as PlannedDish).day >= 0 &&
        (x as PlannedDish).day < DAYS.length &&
        isMealSlot((x as PlannedDish).meal),
    )
  } catch {
    return []
  }
}

export function WeekPlanner({ dishes }: { dishes: Array<[string, number]> }) {
  const [planned, setPlanned] = useState<PlannedDish[]>(loadPlanned)
  const [dragDish, setDragDish] = useState<string | null>(null)
  const [dragOver, setDragOver] = useState<string | null>(null)

  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(planned))
    } catch {
      // 隐私模式/配额满：静默。这一顿的排法丢了下次再排，不影响其它功能。
    }
  }, [planned])

  /** 从"可排菜品"拖到槽位。 */
  const onDrop = useCallback(
    (day: number, meal: MealSlot) => {
      if (!dragDish) return
      // 槽位有上限：一格最多 3 道菜。7 天 × 3 餐 × 3 道 = 63 是这一屏的物理上限，
      // 再多格子会撑到看不清，而"这一格排了几道"本身也没有意义。静默拒绝即可，
      // 不弹提示——拖放场景里弹窗比拒绝更打断人。
      setPlanned((prev) => {
        const inSlot = prev.filter((p) => p.day === day && p.meal === meal).length
        if (inSlot >= 3) return prev
        return [...prev, { dish: dragDish, day, meal }]
      })
      setDragDish(null)
      setDragOver(null)
    },
    [dragDish],
  )

  /** 从槽位移除一道菜。 */
  const removeDish = useCallback((idx: number) => {
    setPlanned((prev) => prev.filter((_, i) => i !== idx))
  }, [])

  /** 清空全部。 */
  const clearAll = useCallback(() => setPlanned([]), [])

  /** 购物清单：按菜名去重计数。 */
  const shoppingList = planned.reduce<Record<string, number>>((acc, p) => {
    acc[p.dish] = (acc[p.dish] ?? 0) + 1
    return acc
  }, {})

  const dishNames = dishes.map(([name]) => name)

  return (
    <section className="wp">
      <div className="wp-head">
        <h3 className="wp-h">本周排餐</h3>
        <span className="wp-sub">拖菜到格子里 · 点菜移除 · 自动生成购物清单</span>
        {planned.length > 0 && (
          <button type="button" className="wp-clear" onClick={clearAll}>
            清空
          </button>
        )}
      </div>

      <div className="wp-body">
        {/* 左侧可排菜品 */}
        <div className="wp-dishes" aria-label="可排菜品">
          <p className="wp-dishes-h">拖这些菜</p>
          {dishNames.length === 0 ? (
            <p className="wp-empty">本周还没有常做的菜，先去今晚房问一句。</p>
          ) : (
            dishNames.map((name) => (
              <div
                key={name}
                className="wp-dish"
                draggable
                onDragStart={() => setDragDish(name)}
                onDragEnd={() => {
                  setDragDish(null)
                  setDragOver(null)
                }}
              >
                {name}
              </div>
            ))
          )}
        </div>

        {/* 右侧网格 */}
        <div className="wp-grid" role="grid">
          <div className="wp-grid-row wp-grid-head">
            <span />
            {DAYS.map((d) => (
              <span key={d}>{d}</span>
            ))}
          </div>
          {MEALS.map((meal) => (
            <div className="wp-grid-row" key={meal}>
              <span className="wp-grid-meal">{meal}</span>
              {DAYS.map((_, dayIdx) => {
                const slotKey = `${dayIdx}-${meal}`
                // 带上全局索引一起过滤：同一槽位里若有两道同名菜，`indexOf(p)` 会
                // 一律返回第一个，点第二个的移除按钮却删掉第一个。用下标配对才对。
                const inSlot = planned
                  .map((p, idx) => ({ p, idx }))
                  .filter(({ p }) => p.day === dayIdx && p.meal === meal)
                return (
                  <div
                    key={slotKey}
                    className={`wp-slot${dragOver === slotKey ? ' is-over' : ''}`}
                    role="gridcell"
                    onDragOver={(e) => {
                      e.preventDefault()
                      setDragOver(slotKey)
                    }}
                    onDragLeave={() => setDragOver(null)}
                    onDrop={() => onDrop(dayIdx, meal)}
                  >
                    {inSlot.map(({ p, idx }) => (
                      <span key={idx} className="wp-slot-item" title="点击移除">
                        {p.dish}
                        <button
                          type="button"
                          className="wp-slot-x"
                          onClick={() => removeDish(idx)}
                          aria-label={`移除 ${p.dish}`}
                        >
                          ×
                        </button>
                      </span>
                    ))}
                  </div>
                )
              })}
            </div>
          ))}
        </div>
      </div>

      {/* 购物清单 */}
      {planned.length > 0 && (
        <div className="wp-shopping">
          <h4 className="wp-shopping-h">购物清单（{Object.keys(shoppingList).length} 种）</h4>
          <ul className="wp-shopping-list">
            {Object.entries(shoppingList).map(([dish, count]) => (
              <li key={dish}>
                <span className="wp-shopping-name">{dish}</span>
                <span className="wp-shopping-count">×{count}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  )
}
