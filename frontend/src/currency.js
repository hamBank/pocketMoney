// All amounts are integer cents (see SPEC.md). Formatting is the frontend's
// job; the symbol will come from /auth/config once auth lands.
const DEFAULT_SYMBOL = '$'

export function formatCents(cents, symbol = DEFAULT_SYMBOL) {
  const sign = cents < 0 ? '-' : ''
  const abs = Math.abs(cents)
  const units = Math.floor(abs / 100)
  const remainder = String(abs % 100).padStart(2, '0')
  return `${sign}${symbol}${units}.${remainder}`
}

// An admin raising a stored amount to more than this multiple of what it
// was gets an "are you sure?" first — catches a slipped decimal ($0.50 →
// $50) before it pays out or becomes a chore's value.
export const LARGE_INCREASE_FACTOR = 2

export function isLargeIncrease(storedCents, newCents) {
  return newCents > storedCents && newCents > storedCents * LARGE_INCREASE_FACTOR
}

// Returns true when it's fine to go ahead: no large increase, or the admin
// confirmed it.
export function confirmLargeIncrease(storedCents, newCents, symbol = DEFAULT_SYMBOL) {
  if (!isLargeIncrease(storedCents, newCents)) return true
  return window.confirm(
    `That raises ${formatCents(storedCents, symbol)} to ${formatCents(newCents, symbol)}` +
      ` — more than ${LARGE_INCREASE_FACTOR * 100}% of the current value. Continue?`,
  )
}
