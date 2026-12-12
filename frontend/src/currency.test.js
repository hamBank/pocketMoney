import { afterEach, describe, expect, it, vi } from 'vitest'
import { confirmLargeIncrease, formatCents, isLargeIncrease } from './currency'

describe('formatCents', () => {
  it('formats whole and fractional amounts', () => {
    expect(formatCents(1234)).toBe('$12.34')
    expect(formatCents(100)).toBe('$1.00')
  })

  it('pads sub-dollar amounts', () => {
    expect(formatCents(5)).toBe('$0.05')
    expect(formatCents(0)).toBe('$0.00')
  })

  it('puts the sign before the symbol for negatives', () => {
    expect(formatCents(-250)).toBe('-$2.50')
  })

  it('accepts a custom symbol', () => {
    expect(formatCents(150, '£')).toBe('£1.50')
  })
})

describe('isLargeIncrease', () => {
  it('flags only increases above 200% of the stored value', () => {
    expect(isLargeIncrease(100, 200)).toBe(false) // exactly 200%
    expect(isLargeIncrease(100, 201)).toBe(true)
    expect(isLargeIncrease(50, 5000)).toBe(true) // slipped decimal
    expect(isLargeIncrease(100, 150)).toBe(false)
    expect(isLargeIncrease(500, 100)).toBe(false) // decreases never prompt
  })

  it('treats any raise from zero as large, but not zero to zero', () => {
    expect(isLargeIncrease(0, 1)).toBe(true)
    expect(isLargeIncrease(0, 0)).toBe(false)
  })

  it('never flags making a penalty bigger (more negative)', () => {
    expect(isLargeIncrease(-100, -500)).toBe(false)
  })
})

describe('confirmLargeIncrease', () => {
  afterEach(() => vi.restoreAllMocks())

  it('does not ask for ordinary changes', () => {
    const confirm = vi.spyOn(window, 'confirm')
    expect(confirmLargeIncrease(100, 150)).toBe(true)
    expect(confirm).not.toHaveBeenCalled()
  })

  it('asks for large increases and returns the answer', () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    expect(confirmLargeIncrease(50, 5000)).toBe(false)
    expect(confirm.mock.calls[0][0]).toContain('$0.50 to $50.00')
    confirm.mockReturnValue(true)
    expect(confirmLargeIncrease(50, 5000)).toBe(true)
  })
})
