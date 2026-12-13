// Central tooltip text for the Simple view. Keep every sentence short and jargon-free.
export const GLOSSARY = {
  btcPrice: 'CF Benchmarks BRTI — the index Kalshi settles on.',
  strike: 'The price line for this market. If the settlement average finishes at or above it, UP wins. Below it, DOWN wins.',
  settlement: 'Kalshi settles on the average of the index over the last 60 seconds before close.',
  countdown: 'Each market lasts 15 minutes. When the clock hits zero the market settles.',
  fairValue: 'Our estimate of what the contract is worth.',
  buyPrice: 'What you would pay right now to buy one contract. A contract pays 100¢ if it wins and 0¢ if it loses.',
  score: 'A 0–100 rating of how good this trade looks. The tick mark is the minimum we need before suggesting a trade.',
  keyLevels: 'Nearest price levels where BTC has recently bounced (support) or been turned back (resistance).',
  target: 'Where BTC needs to reach for the trade plan to work.',
  stop: 'If BTC falls (or rises) to here, the trade idea has failed — get out.',
  mock: 'The backend is generating made-up market data. Do not trade on it.',
  fixture: 'Built-in sample data (?fixture). Not connected to the backend.',
  paper: 'Practice trades with pretend money, so you can see how the signals would have done.',
} as const;
