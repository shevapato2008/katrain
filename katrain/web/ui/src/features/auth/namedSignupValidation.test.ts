import { expect, it } from 'vitest';
import { newPasswordValid, publicUsernameError } from './namedSignupValidation';

it('counts username code points and reserves internal and system names', () => {
  expect(publicUsernameError('𠮷'.repeat(24))).toBeNull();
  expect(publicUsernameError('𠮷'.repeat(25))).toBe('invalid_public_username');
  expect(publicUsernameError('棋')).toBe('invalid_public_username');
  for (const name of ['Guest', 'admin', 'u_用户', 'admin:fan']) expect(publicUsernameError(name)).not.toBeNull();
  expect(publicUsernameError('棋手_1-𠮷')).toBeNull();
});

it('requires 6+ code points with ASCII letter and digit, 72 UTF-8 bytes, retains spaces and rejects NUL', () => {
  expect(newPasswordValid('ab123')).toBe(false);
  expect(newPasswordValid('ab1234')).toBe(true);
  expect(newPasswordValid('abcdef')).toBe(false);
  expect(newPasswordValid('123456')).toBe(false);
  expect(newPasswordValid('𠮷'.repeat(15))).toBe(false);
  expect(newPasswordValid('中'.repeat(23) + 'a1')).toBe(true);
  expect(newPasswordValid('中'.repeat(24) + 'a1')).toBe(false);
  expect(newPasswordValid(' ab12 ')).toBe(true);
  expect(newPasswordValid('abc123\0def')).toBe(false);
  expect(newPasswordValid('αβγδε1')).toBe(false);
  expect(newPasswordValid('abcdef١')).toBe(false);
});
