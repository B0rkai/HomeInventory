import { useState } from 'react'
import type { ItemOut, PlacePut, RequestOut, TripOut } from './api'
import { cap, dayChip, dayFrom, dayOf, today } from './days'
import { groupName, sectionByGroup, subheaded } from './groups'
import { needsPlace, useHouse } from './house'
import { Named } from './Named'
import { href, type ShopTab } from './route'
import { buyRows, laterFrom, lotsFor, tripOf, type BuyRow } from './shopping'
import { t } from './strings'
import { placePath, treeOrder } from './tree'
import { byItem, fullName, memberNames, oneName } from './variants'

type Tab = { key: ShopTab; label: string; rows: BuyRow[]; trip?: TripOut }

/**
 * The shop: the lines to buy, one row an item, ticked into the basket as they go in (the
 * ticked ones drop to the bottom); once home and things are put away, "Végeztem" buys
 * what's in the basket. With trips planned, one trip's lines at a time.
 */
export function ShopPage({ tab }: { tab?: ShopTab }) {
  const { me, house, actions } = useHouse()
  const [finishing, setFinishing] = useState(false)
  // Rows opened into their members: they stay where they are while picking.
  const [opened, setOpened] = useState<number[]>([])
  if (!house) return null
  const now = today()
  // Refills are fetched from another place, not bought: they stay on the to-do list.
  const rows = buyRows(
    house.requests.filter((request) => request.kind === 'buy'),
    house,
  ).filter((row) => !lotsFor(row, house).length)
  const trips = house.trips
  const tabs: Tab[] = trips.length
    ? [
        ...trips.map((trip) => ({
          key: trip.id,
          label: dayChip(trip.day),
          rows: rows.filter((row) => tripOf(row, trips)?.id === trip.id),
          trip,
        })),
        {
          key: 'none' as const,
          label: t.shop.noTrip,
          rows: rows.filter((row) => !tripOf(row, trips) && !laterFrom(row, now)),
        },
        {
          key: 'later' as const,
          label: t.shop.later,
          rows: rows.filter((row) => !tripOf(row, trips) && laterFrom(row, now)),
        },
      ].filter((each) => 'trip' in each || each.rows.length > 0)
    : []
  const current = tabs.find((each) => each.key === tab) ?? tabs[0]
  const shown = current ? current.rows : rows.filter((row) => !laterFrom(row, now))
  // With no trip planned, what's not worth buying yet comes after, faded.
  const later = current ? [] : rows.filter((row) => laterFrom(row, now))
  const trip = current?.trip

  const inBasket = (row: BuyRow) =>
    !opened.includes(row.key) && row.requests.some((request) => request.basket_by_id !== null)
  const rowProps = (row: BuyRow) => ({
    row,
    open: opened.includes(row.key),
    onOpen: (open: boolean) =>
      setOpened(open ? [...opened, row.key] : opened.filter((key) => key !== row.key)),
  })
  const toGet = shown.filter((row) => !inBasket(row))
  const basket = shown.filter(inBasket)
  const mineInBasket = house.requests.filter((request) => request.basket_by_id === me.id)
  const sections = sectionByGroup(
    toGet,
    (row) => row.item,
    house.groups,
    (a, b) => byItem(a.item, b.item),
  )
  const headed = sections.length > 1 || sections[0]?.group !== undefined

  return (
    <>
      <h2>{t.shop.title}</h2>
      {tabs.length > 0 && (
        <div className="group-tabs" role="tablist">
          {tabs.map((each) => (
            <a
              key={each.key}
              role="tab"
              className="chip"
              aria-selected={each === current}
              href={href.shop(each.key)}
              onClick={(event) => {
                event.preventDefault()
                window.location.replace(href.shop(each.key))
              }}
            >
              {each.label} {each.rows.length}
            </a>
          ))}
        </div>
      )}

      <section className="card shop-head">
        <div className="section-head">
          <h3>{trip ? cap(t.shop.trip(dayOf(trip.day))) : (current?.label ?? t.shop.title)}</h3>
          <button
            type="button"
            className="small-button"
            disabled={finishing || (!mineInBasket.length && !trip)}
            onClick={() =>
              mineInBasket.some(needsPlace)
                ? setFinishing(true)
                : actions.finishShopping(trip?.id ?? null, [])
            }
          >
            ✓ {t.shop.done(mineInBasket.length)}
          </button>
        </div>
        {trip && <TripWho trip={trip} />}
        {current?.key === 'none' && <p className="small muted">{t.shop.noTripHint}</p>}
        <p className="small muted">{t.shop.doneHint}</p>
        {finishing && (
          <PlacesForm
            requests={mineInBasket.filter(needsPlace)}
            onCancel={() => setFinishing(false)}
            onDone={(places) => {
              setFinishing(false)
              actions.finishShopping(trip?.id ?? null, places)
            }}
          />
        )}
      </section>

      {toGet.length === 0 && (
        <div className="card">
          <p>{basket.length ? t.shop.allIn : t.shop.nothing}</p>
        </div>
      )}
      {sections.length > 0 && (
        <section className="card">
          {sections.map((section) => (
            <div key={section.group?.id ?? ''} className="category-group">
              {headed && (
                <div className="section-head category-head">
                  <h4>{groupName(section.group)}</h4>
                </div>
              )}
              {section.subs.map(({ sub, list }) => (
                <div key={sub?.id ?? ''} className="subgroup">
                  {subheaded(section) && (
                    <h5 className="subgroup-head">{sub ? sub.name : t.items.groupItself}</h5>
                  )}
                  <ul className="shop-list">
                    {list.map((row) => (
                      <ShopRow key={row.key} {...rowProps(row)} />
                    ))}
                  </ul>
                </div>
              ))}
            </div>
          ))}
        </section>
      )}

      {later.length > 0 && (
        <section className="card later-list">
          <h3>{t.todo.later}</h3>
          <p className="small muted">{t.todo.laterHint}</p>
          <ul className="shop-list">
            {later.map((row) => (
              <ShopRow key={row.key} {...rowProps(row)} />
            ))}
          </ul>
        </section>
      )}

      {basket.length > 0 && (
        <section className="card basket">
          <h3>{t.shop.basket(basket.length)}</h3>
          <ul className="shop-list">
            {basket.map((row) => (
              <ShopRow key={row.key} {...rowProps(row)} />
            ))}
          </ul>
        </section>
      )}
    </>
  )
}

/** Who goes on a trip, and "Megyek" / "Mégsem megyek". */
export function TripWho({ trip }: { trip: TripOut }) {
  const { me, actions } = useHouse()
  return (
    <p className="small trip-who">
      {trip.goer_id === null ? (
        <>
          <span className="muted">{t.shop.nobodyGoes}</span>{' '}
          <button
            type="button"
            className="secondary small-button"
            onClick={() => void actions.goOnTrip(trip.id)}
          >
            {t.shop.go}
          </button>
        </>
      ) : trip.goer_id === me.id ? (
        <>
          <span className="claim">{t.shop.youGo}</span>{' '}
          <button
            type="button"
            className="link-button"
            onClick={() => void actions.leaveTrip(trip.id)}
          >
            {t.shop.leave}
          </button>
        </>
      ) : (
        <span>{t.shop.goes(trip.goer_name ?? '')}</span>
      )}
    </p>
  )
}

/**
 * One thing to buy with its tick box. Where any of several will do, tapping its name opens
 * them, each ticked on its own (several at once); any of them ticks the row.
 */
function ShopRow({
  row,
  open,
  onOpen,
}: {
  row: BuyRow
  open: boolean
  onOpen: (open: boolean) => void
}) {
  const { me, house, actions } = useHouse()
  if (!house) return null
  const ids = row.requests.map((request) => request.id)
  const other = row.requests.find(
    (request) => request.basket_by_id !== null && request.basket_by_id !== me.id,
  )
  const ticked = row.requests.some((request) => request.basket_by_id === me.id)
  const picks = [...new Set(row.requests.flatMap((request) => request.basket_items))]
  const members = row.members && row.members.length > 1 ? row.members : undefined
  const name = fullName(row.item)
  const pick = (member: ItemOut) => {
    const next = picks.includes(member.id)
      ? picks.filter((id) => id !== member.id)
      : [...picks, member.id]
    actions.basket(ids, next.length ? next : null)
  }
  const from = laterFrom(row)
  // One line: what's picked of a family, else when it's worth buying, or whose basket.
  const note =
    (ticked && members && picks.length
      ? members
          .filter((member) => picks.includes(member.id))
          .map((member) => (oneName(members) ? member.variant : member.name))
          .join(', ')
      : undefined) ??
    (other ? t.shop.inBasketOf(other.basket_by_name ?? '') : undefined) ??
    (from ? t.todo.buyFrom(dayFrom(from)) : undefined)
  return (
    <li className={ticked || other ? 'ticked' : undefined}>
      <div className="shop-row">
        <button
          type="button"
          role="checkbox"
          className="tick"
          aria-checked={ticked || Boolean(other)}
          aria-label={ticked ? t.shop.untick(name) : t.shop.tick(name)}
          disabled={Boolean(other)}
          onClick={() => actions.basket(ids, ticked ? null : picks)}
        >
          {(ticked || other) && '✓'}
        </button>
        {members ? (
          <button
            type="button"
            className="shop-name shop-group"
            aria-expanded={open}
            title={
              oneName(members)
                ? t.items.anyKind
                : t.items.anyOf(memberNames(members, house.items).join(', '))
            }
            onClick={() => onOpen(!open)}
          >
            <Named thing={row.item} kind="item" note={note ?? t.shop.kinds(members.length)} />
            <span className="shop-open" aria-hidden="true">
              {open ? '▴' : '▾'}
            </span>
          </button>
        ) : (
          <span className="shop-name">
            <Named thing={row.item} kind="item" note={note} />
          </span>
        )}
      </div>
      {members && open && !other && (
        <ul className="shop-members">
          <li className="small muted">{t.shop.pick}</li>
          {members.map((member) => {
            const on = ticked && picks.includes(member.id)
            const label = oneName(members)
              ? (member.variant ?? t.items.noVariant)
              : fullName(member)
            return (
              <li key={member.id}>
                <button
                  type="button"
                  role="checkbox"
                  className="tick small-tick"
                  aria-checked={on}
                  aria-label={on ? t.shop.untick(label) : t.shop.tick(label)}
                  onClick={() => pick(member)}
                >
                  {on && '✓'}
                </button>
                <span>{label}</span>
              </li>
            )
          })}
        </ul>
      )}
    </li>
  )
}

/** Before being done: where each item with no place goes. */
function PlacesForm({
  requests,
  onCancel,
  onDone,
}: {
  requests: RequestOut[]
  onCancel: () => void
  onDone: (places: PlacePut[]) => void
}) {
  const { house } = useHouse()
  const [chosen, setChosen] = useState<Record<number, number>>({})
  if (!house) return null
  const itemName = (request: RequestOut) => {
    const item = house.items.find((each) => each.id === request.item_id)
    return item ? fullName(item) : ''
  }
  const ready = requests.every((request) => chosen[request.id] !== undefined)
  return (
    <div className="places-form">
      <p className="small">{t.shop.wherePut}</p>
      {requests.map((request) => (
        <label key={request.id} className="which-bought">
          <span>{itemName(request)}</span>
          <select
            value={chosen[request.id] ?? ''}
            onChange={(event) => setChosen({ ...chosen, [request.id]: Number(event.target.value) })}
          >
            <option value="" disabled>
              {t.todo.pickPlace}
            </option>
            {treeOrder(house.locations).map((location) => (
              <option key={location.id} value={location.id}>
                {placePath(house.locations, location.id)}
              </option>
            ))}
          </select>
        </label>
      ))}
      <div className="row">
        <button
          type="button"
          disabled={!ready}
          onClick={() =>
            onDone(
              requests.map((request) => ({
                request_id: request.id,
                location_id: chosen[request.id],
              })),
            )
          }
        >
          {t.shop.confirm}
        </button>
        <button type="button" className="secondary" onClick={onCancel}>
          {t.shop.cancel}
        </button>
      </div>
    </div>
  )
}
