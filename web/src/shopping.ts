import type { ItemOut, RequestOut, StockOut, TripOut } from './api'
import { dayOf, today } from './days'
import type { House } from './house'
import { asGroup, groupMembers, interchangeable } from './variants'

/**
 * Buy requests as the list shows them: one row an item, however many places want it;
 * where any variant (or any of a family) will do, one row for them all, under the first
 * one's id, shown without a variant (or as the family). One written on the list by hand
 * has no item: it stands in as one of its own, under its request's id made negative (it
 * has no stock and no page).
 */
export type BuyRow = {
  // The row's item id (negative for a written line).
  key: number
  // The item as shown: the family, or the line's own name.
  item: ItemOut
  requests: RequestOut[]
  // Where any of several will do: those.
  members?: ItemOut[]
}

export function buyRows(requests: RequestOut[], house: House): BuyRow[] {
  const { items } = house
  const itemsById = new Map(items.map((item) => [item.id, item]))
  const rows = new Map<number, BuyRow>()
  for (const request of requests) {
    if (request.kind !== 'buy') continue
    if (request.name !== null) {
      rows.set(-request.id, {
        key: -request.id,
        item: writtenItem(request),
        requests: [request],
      })
      continue
    }
    const item = request.item_id !== null ? itemsById.get(request.item_id) : undefined
    if (!item) continue
    let key = item.id
    let shown = item
    let members: ItemOut[] | undefined
    if (interchangeable(item)) {
      members = groupMembers(item, items)
      key = members[0].id
      shown = { ...asGroup(itemsById.get(key)!, items), id: key }
    }
    const row = rows.get(key)
    if (row) row.requests.push(request)
    else rows.set(key, { key, item: shown, requests: [request], members })
  }
  return [...rows.values()]
}

/** A line written on the list by hand, as an item of its own. */
export function writtenItem(request: RequestOut): ItemOut {
  return {
    id: -request.id,
    name: request.name ?? '',
    variant: null,
    group_id: null,
    icon: null,
    restock: false,
    keeps_days: null,
    keeps_any_time: false,
    any_variant: false,
    family: null,
    substitute_ids: [],
  }
}

/** The item ids a row stands for. */
export function rowIds(row: BuyRow): number[] {
  return row.members ? row.members.map((member) => member.id) : [row.key]
}

/** Where another place has lots of a row's item: fetch from there instead of buying.
 * Places that want it themselves don't count, whichever list they're on. */
export function lotsFor(row: BuyRow, house: House): StockOut[] {
  const ids = rowIds(row)
  const wantedAt = new Set(
    house.requests
      .filter((request) => request.item_id !== null && ids.includes(request.item_id))
      .map((request) => request.location_id),
  )
  return house.stock.filter(
    (stock) =>
      ids.includes(stock.item_id) && stock.level === 'lots' && !wantedAt.has(stock.location_id),
  )
}

/** Fresh food for a cooking not worth buying yet: from when, the earliest of its places'. */
export function laterFrom(row: BuyRow, now = today()): string | null {
  const days = row.requests.map((request) => request.buy_from)
  return days.every((day) => day !== null && day > now) ? [...days].sort()[0]! : null
}

/** The trip a row is bought on: its first line's (they're settled alike). */
export function tripOf(row: BuyRow, trips: TripOut[]): TripOut | undefined {
  const ids = new Set(row.requests.map((request) => request.trip_id))
  return trips.find((trip) => ids.has(trip.id))
}

/** The trip a line with this window goes on, as the server puts it (trip_lines.py): fresh
 * food (`from` set) the last inside, anything else the first. */
export function tripFor(
  trips: TripOut[],
  from: string | null,
  until: string | null,
): TripOut | undefined {
  const fits = trips.filter(
    (trip) => (from === null || trip.day >= from) && (until === null || trip.day <= until),
  )
  return from !== null ? fits.at(-1) : fits[0]
}

/** "pénteki, szombati": trips by their day. */
export function tripDays(trips: TripOut[]): string {
  return [...new Set(trips.map((trip) => dayOf(trip.day)))].join(', ')
}
