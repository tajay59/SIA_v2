import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  accountAdminUrl,
  accountUrl,
  authMode,
  RETURN_TO_MAX,
  SIGN_IN_ERRORS,
  signInError,
  signInUrl,
  signOutTarget,
  suiteMode,
} from '../src/auth-mode'

afterEach(() => vi.unstubAllEnvs())

describe('auth mode (VITE_AUTH_MODE)', () => {
  it('is own unless the build says suite', () => {
    expect(authMode()).toBe('own')
    expect(suiteMode()).toBe(false)
    vi.stubEnv('VITE_AUTH_MODE', 'own')
    expect(suiteMode()).toBe(false)
    vi.stubEnv('VITE_AUTH_MODE', 'something-else')
    expect(authMode()).toBe('own')
  })

  it('is suite when the build says so', () => {
    vi.stubEnv('VITE_AUTH_MODE', 'suite')
    expect(authMode()).toBe('suite')
    expect(suiteMode()).toBe(true)
  })
})

describe('signInUrl (the session service entry)', () => {
  it('names the app', () => {
    expect(signInUrl('shop')).toBe('/api/identity/v1/auth/login?app=shop')
    expect(signInUrl('sia')).toBe('/api/identity/v1/auth/login?app=sia')
  })

  it('carries a path of this app as returnTo, encoded', () => {
    expect(signInUrl('shop', '/requests/R1?tab=files')).toBe('/api/identity/v1/auth/login?app=shop&returnTo=%2Frequests%2FR1%3Ftab%3Dfiles')
    expect(signInUrl('sia', ['/pick', '/other'])).toBe('/api/identity/v1/auth/login?app=sia&returnTo=%2Fpick')
  })

  it('leaves out the home page, other sites and anything too long for the service', () => {
    const bare = '/api/identity/v1/auth/login?app=shop'
    expect(signInUrl('shop', '/')).toBe(bare)
    expect(signInUrl('shop', 'https://elsewhere.example/')).toBe(bare)
    expect(signInUrl('shop', '//elsewhere.example')).toBe(bare)
    expect(signInUrl('shop', '/\\elsewhere.example')).toBe(bare)
    expect(signInUrl('shop', 42)).toBe(bare)
    expect(signInUrl('shop', `/${'a'.repeat(RETURN_TO_MAX)}`)).toBe(bare)
    expect(signInUrl('shop', `/${'a'.repeat(RETURN_TO_MAX - 1)}`)).toContain('&returnTo=%2Faaa')
  })
})

describe('signOutTarget (where logout sends the browser)', () => {
  it('accepts web addresses only', () => {
    expect(signOutTarget('https://signin.example/logout?x=1')).toBe('https://signin.example/logout?x=1')
    expect(signOutTarget('http://localhost:9000/logout')).toBe('http://localhost:9000/logout')
    expect(signOutTarget('javascript:alert(1)')).toBeUndefined()
    expect(signOutTarget('data:text/html,x')).toBeUndefined()
    expect(signOutTarget('/logout')).toBeUndefined()
    expect(signOutTarget('')).toBeUndefined()
    expect(signOutTarget(undefined)).toBeUndefined()
    expect(signOutTarget({ redirectTo: 'https://signin.example/' })).toBeUndefined()
  })
})

describe('signInError (/login?error=)', () => {
  it('has a plain message for every code the session service sends', () => {
    const codes = ['access_denied', 'no_access', 'account_conflict', 'unavailable', 'signin_failed']
    expect(Object.keys(SIGN_IN_ERRORS).sort()).toEqual([...codes].sort())
    const messages = codes.map((c) => signInError(c))
    for (const m of messages) expect(m && m.length > 20).toBe(true)
    expect(new Set(messages).size).toBe(codes.length)
  })

  it('says nothing without a code', () => {
    expect(signInError(undefined)).toBeUndefined()
    expect(signInError('')).toBeUndefined()
    expect(signInError(null)).toBeUndefined()
  })

  it('falls back to the general message for an unknown code, never echoing it', () => {
    expect(signInError('<b>made up</b>')).toBe(SIGN_IN_ERRORS.signin_failed)
    expect(signInError('toString')).toBe(SIGN_IN_ERRORS.signin_failed)
    expect(signInError(['no_access', 'unavailable'])).toBe(SIGN_IN_ERRORS.no_access)
  })
})

describe('links to the sign-in service', () => {
  it('come from build settings, with neutral placeholders', () => {
    expect(new URL(accountUrl()).hostname).toMatch(/\.example$/)
    expect(new URL(accountAdminUrl()).hostname).toMatch(/\.example$/)
    vi.stubEnv('VITE_ACCOUNT_URL', 'https://id.test/profile')
    vi.stubEnv('VITE_ACCOUNT_ADMIN_URL', 'https://id.test/admin')
    expect(accountUrl()).toBe('https://id.test/profile')
    expect(accountAdminUrl()).toBe('https://id.test/admin')
  })
})
