import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ChoreManager from './ChoreManager'

const CHORE = {
  id: 7,
  name: 'Feed chickens',
  description: null,
  value: 50,
  schedule: 'none',
  schedule_config: null,
  claim_mode: 'per_user',
  cooldown_minutes: 5,
  assignee_ids: null,
  is_active: true,
}

function respond(body) {
  return { ok: true, status: 200, json: async () => body, headers: { get: () => null } }
}

beforeEach(() => {
  global.fetch = vi.fn(async (path, { method = 'GET' } = {}) => {
    if (method === 'PATCH') return respond(CHORE)
    return respond(path.startsWith('/chores') ? [CHORE] : [])
  })
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const patches = () => global.fetch.mock.calls.filter(([, init]) => init?.method === 'PATCH')

async function editValueTo(text) {
  render(<ChoreManager symbol="$" />)
  fireEvent.click(await screen.findByText('Edit'))
  fireEvent.change(screen.getByDisplayValue('0.50'), { target: { value: text } })
  fireEvent.click(screen.getByText('Save changes'))
}

describe('ChoreManager value increase check', () => {
  it('saves without asking when the value stays within 200%', async () => {
    const confirm = vi.spyOn(window, 'confirm')
    await editValueTo('1.00')
    await waitFor(() => expect(patches()).toHaveLength(1))
    expect(confirm).not.toHaveBeenCalled()
  })

  it('does not save a large increase the admin backs out of', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    await editValueTo('50.00')
    expect(confirm).toHaveBeenCalledOnce()
    await new Promise((resolve) => setTimeout(resolve, 0))
    expect(patches()).toHaveLength(0)
    expect(screen.getByDisplayValue('50.00')).toBeTruthy() // form kept for fixing
  })

  it('saves a large increase once confirmed', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    await editValueTo('50.00')
    await waitFor(() => expect(patches()).toHaveLength(1))
    expect(JSON.parse(patches()[0][1].body).value).toBe(5000)
  })
})
