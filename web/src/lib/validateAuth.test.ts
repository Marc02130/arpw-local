import { validateLoginFields, validatePassword } from './validateAuth'

describe('validateAuth', () => {
  it('requires 8 character passwords', () => {
    expect(validatePassword('short')).toBe('Password must be at least 8 characters')
    expect(validatePassword('1234567')).toBe('Password must be at least 8 characters')
    expect(validatePassword('12345678')).toBeUndefined()
  })

  it('requires name and confirm on sign up', () => {
    const errors = validateLoginFields(
      {
        email: 'ada@example.com',
        password: 'secret1',
        confirmPassword: 'other',
        fullName: 'A',
      },
      true,
    )
    expect(errors.fullName).toBeDefined()
    expect(errors.confirmPassword).toBe('Passwords do not match')
  })
})
