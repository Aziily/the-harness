// Settings › Channels (Identity): full inline chat channel management scoped to the
// selected Ghost Bot (`ctx.id`), backed by pages/connectors.js channel flows.
import { drawChannelsPage } from './connectors.js'

export const identity = true

export async function draw(ctx) {
    return drawChannelsPage(ctx)
}

export function actions() {}
