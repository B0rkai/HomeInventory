import { dayFor, dayOf, dayTitle } from './days'
import { t } from './strings'

/** What the server sends for a notification (server/src/homeinventory/notify.py). */
export type PushMessage = {
  event:
    | 'reported'
    | 'claimed'
    | 'done'
    | 'fetched'
    | 'refilled'
    | 'due'
    | 'reminder'
    | 'assigned'
    | 'planned'
    | 'moved'
    | 'dropped'
    | 'window'
    | 'trip'
    | 'going'
    | 'shopped'
  kind: 'buy' | 'chore' | 'cooking' | 'trip'
  name: string
  variant: string | null
  place: string | null
  level: 'lots' | 'plenty' | 'low' | 'out' | null
  actor: string | null
  tag: string
  url: string
  // A cooking's or a trip's day ("2026-11-22").
  day?: string | null
  // A trip's lines: how many.
  count?: number | null
}

/** The notification's title and body, in Hungarian. */
export function notificationText(message: PushMessage): { title: string; body: string } {
  const name = message.variant ? `${message.name} · ${message.variant}` : message.name
  // Written on the shopping list by hand: it has no place.
  const written = message.kind === 'buy' && message.place === null
  const place = message.place ?? (written ? t.notify.shoppingList : t.notify.wholeHouse)
  const actor = message.actor ?? ''
  switch (message.event) {
    case 'reported':
      if (written) return { title: t.notify.listed(name), body: t.notify.listedBy(actor) }
      return message.kind === 'buy'
        ? {
            title: t.notify.reportedBuy(t.levels[message.level ?? 'low'], name),
            body: t.notify.reportedBy(place, actor),
          }
        : { title: name, body: t.notify.reportedChoreBy(place, actor) }
    case 'claimed':
      return { title: t.notify.claimed(actor, name), body: place }
    case 'done':
      return {
        title:
          message.kind === 'buy' ? t.notify.bought(actor, name) : t.notify.choreDone(actor, name),
        body: place,
      }
    case 'fetched':
      return { title: t.notify.fetched(actor, name), body: place }
    case 'refilled':
      return { title: t.notify.refilled(name), body: t.notify.refilledBy(place, actor) }
    case 'reminder':
      return { title: t.notify.reminder(actor, name), body: t.notify.reminderBody(place) }
    case 'due':
      return { title: t.notify.due(name), body: place }
    case 'assigned':
      return { title: t.notify.assigned(name), body: t.notify.assignedBy(place, actor) }
    case 'planned':
      return {
        title: t.notify.planned(actor, name),
        body: message.day ? dayTitle(message.day) : '',
      }
    case 'moved':
      return { title: t.notify.moved(actor, name), body: message.day ? dayTitle(message.day) : '' }
    case 'dropped':
      return {
        title: t.notify.dropped(actor, name),
        body: message.day ? dayTitle(message.day) : '',
      }
    case 'window':
      return {
        title: t.notify.window(name),
        body: message.day ? t.notify.windowFor(dayFor(message.day)) : place,
      }
    case 'trip':
      return {
        title: t.notify.tripToday,
        body: [t.shop.itemsOn(message.count ?? 0), message.actor && t.shop.goes(actor)]
          .filter(Boolean)
          .join(' · '),
      }
    case 'going':
      return {
        title: t.notify.going(actor, message.day ? dayOf(message.day) : ''),
        body: t.shop.itemsOn(message.count ?? 0),
      }
    case 'shopped':
      return { title: t.notify.shopped(actor), body: t.shop.itemsOn(message.count ?? 0) }
  }
}
