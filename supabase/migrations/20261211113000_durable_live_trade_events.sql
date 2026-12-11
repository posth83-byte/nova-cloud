-- Durable, append-only journal for confirmed Kraken Spot fills.
-- Existing live-state trade rows are copied once so historical reporting survives
-- the bounded 500-event in-state cache.
create table if not exists public.jarvis_live_trade_events (
    client_order_id text primary key,
    pair_symbol text not null,
    side text not null check (side in ('buy', 'sell')),
    trade_timestamp timestamptz not null,
    quantity numeric not null check (quantity >= 0),
    gross_sek numeric not null check (gross_sek >= 0),
    fee_sek numeric not null check (fee_sek >= 0),
    realized_pnl_sek numeric,
    realized_pnl_status text not null,
    event jsonb not null,
    created_at timestamptz not null default now()
);

create index if not exists jarvis_live_trade_events_timestamp_idx
    on public.jarvis_live_trade_events (trade_timestamp desc);

alter table public.jarvis_live_trade_events enable row level security;
revoke all on table public.jarvis_live_trade_events from anon, authenticated;
grant all on table public.jarvis_live_trade_events to service_role;

insert into public.jarvis_live_trade_events (
    client_order_id, pair_symbol, side, trade_timestamp, quantity,
    gross_sek, fee_sek, realized_pnl_sek, realized_pnl_status, event
)
select
    trade_event.item->>'client_order_id',
    coalesce(nullif(trade_event.item->>'pair', ''), 'UNKNOWN'),
    trade_event.item->>'side',
    (trade_event.item->>'timestamp')::timestamptz,
    coalesce(nullif(trade_event.item->>'quantity', '')::numeric, 0),
    coalesce(nullif(trade_event.item->>'cost_sek', '')::numeric, 0),
    coalesce(nullif(trade_event.item->>'fee_sek', '')::numeric, 0),
    nullif(trade_event.item->>'realized_pnl_sek', '')::numeric,
    coalesce(nullif(trade_event.item->>'realized_pnl_status', ''), 'unknown'),
    trade_event.item
from public.jarvis_live_trading_state state_row
cross join lateral jsonb_array_elements(
    coalesce(state_row.state->'trades', '[]'::jsonb)
) as trade_event(item)
where coalesce(trade_event.item->>'client_order_id', '') <> ''
  and coalesce(trade_event.item->>'side', '') in ('buy', 'sell')
  and coalesce(trade_event.item->>'timestamp', '') <> ''
on conflict (client_order_id) do nothing;
