// @vitest-environment jsdom
import { afterEach, expect, test, vi } from 'vitest';

afterEach(() => {
  vi.resetModules();
  vi.unstubAllGlobals();
});

test('boxUrls resolves smartbox-ui.localhost when hosted there and 127.0.0.1 otherwise', async () => {
  vi.stubGlobal('location', new URL('http://smartbox-ui.localhost:8081/kiosk'));
  const s4 = await import('./boxUrls');
  expect(s4.LAUNCHER_URL).toBe('http://smartbox-ui.localhost:8080/launcher');
  expect(s4.LAUNCHER_LOGIN_URL).toBe('http://smartbox-ui.localhost:8080/launcher?authmode=login');
  expect(s4.LAUNCHER_REGISTER_URL).toBe('http://smartbox-ui.localhost:8080/launcher?logout=1&authmode=register');

  vi.resetModules();
  vi.stubGlobal('location', new URL('http://127.0.0.1:8081/kiosk'));
  const legacy = await import('./boxUrls');
  expect(legacy.LAUNCHER_URL).toBe('http://127.0.0.1:8080/launcher');
  expect(legacy.LAUNCHER_LOGIN_URL).toBe('http://127.0.0.1:8080/launcher?authmode=login');
});
