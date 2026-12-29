import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { API } from '../../api';
import PhoneBindBanner from './PhoneBindBanner';

const auth = {
  user: { uuid: 'uuid-player-1', username: 'player1', is_admin: false } as { uuid?: string; username: string; is_admin?: boolean } | null,
  isGuest: false,
  isStrictBoxKiosk: false,
  identityKey: 'uuid-player-1',
  token: 'token-1',
};
vi.mock('../../context/AuthContext', () => ({ useAuth: () => auth }));

const DAY_MS = 24 * 60 * 60 * 1000;
const dismissKey = (id: string) => `smartbox_bind_banner_v1:u:${id}`;

beforeEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
  Object.assign(auth, {
    user: { uuid: 'uuid-player-1', username: 'player1', is_admin: false },
    isGuest: false,
    isStrictBoxKiosk: false,
    identityKey: 'uuid-player-1',
    token: 'token-1',
  });
  vi.spyOn(API, 'phoneStatus').mockResolvedValue({ bound: false });
  vi.spyOn(API, 'createPhoneBindChallenge').mockResolvedValue({ challenge_id: 'bind-ch', retry_after: 60, expires_in: 300, delivery: 'sent' });
  vi.spyOn(API, 'phoneBind').mockResolvedValue({ bound: true, masked_phone: '138****8000', signup_grant_credits: 2000 });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('PhoneBindBanner', () => {
  it.each([
    ['guest', { isGuest: true, user: { uuid: 'g', username: 'guest', is_admin: false } }],
    ['admin', { user: { uuid: 'a', username: 'admin', is_admin: false } }],
    ['is_admin flag', { user: { uuid: 'a', username: 'ops', is_admin: true } }],
    ['strict box kiosk', { isStrictBoxKiosk: true }],
    ['null user', { user: null }],
  ])('stays hidden and makes no status request for %s', (_label, patch) => {
    Object.assign(auth, patch);
    render(<PhoneBindBanner />);
    expect(screen.queryByTestId('phone-bind-banner')).not.toBeInTheDocument();
    expect(API.phoneStatus).not.toHaveBeenCalled();
  });

  it('stays hidden when the account already has a bound phone', async () => {
    vi.mocked(API.phoneStatus).mockResolvedValue({ bound: true, masked_phone: '138****8000' });
    render(<PhoneBindBanner />);
    await waitFor(() => expect(API.phoneStatus).toHaveBeenCalledOnce());
    expect(screen.queryByTestId('phone-bind-banner')).not.toBeInTheDocument();
  });

  it('renders for an unbound real user and persists dismissal 7d x 2 then 30d per user uuid', async () => {
    const now = new Date('2026-12-25T00:00:00Z').getTime();
    vi.spyOn(Date, 'now').mockReturnValue(now);
    const { unmount } = render(<PhoneBindBanner />);
    expect(await screen.findByTestId('phone-bind-banner')).toBeInTheDocument();

    // 1st dismiss -> 7d
    fireEvent.click(screen.getByRole('button', { name: '暂不' }));
    expect(screen.queryByTestId('phone-bind-banner')).not.toBeInTheDocument();
    expect(JSON.parse(localStorage.getItem(dismissKey('uuid-player-1'))!)).toEqual({ count: 1, until: now + 7 * DAY_MS });
    unmount();

    // Before 7d -> still hidden
    vi.spyOn(Date, 'now').mockReturnValue(now + 6 * DAY_MS);
    const r2 = render(<PhoneBindBanner />);
    await waitFor(() => expect(API.phoneStatus).toHaveBeenCalledTimes(1));
    expect(screen.queryByTestId('phone-bind-banner')).not.toBeInTheDocument();
    r2.unmount();

    // After 7d -> shown again, 2nd dismiss -> 7d
    const t2 = now + 7 * DAY_MS + 1000;
    vi.spyOn(Date, 'now').mockReturnValue(t2);
    const r3 = render(<PhoneBindBanner />);
    expect(await screen.findByTestId('phone-bind-banner')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '暂不' }));
    expect(JSON.parse(localStorage.getItem(dismissKey('uuid-player-1'))!)).toEqual({ count: 2, until: t2 + 7 * DAY_MS });
    r3.unmount();

    // After 2nd 7d -> shown again, 3rd dismiss -> 30d
    const t3 = t2 + 7 * DAY_MS + 1000;
    vi.spyOn(Date, 'now').mockReturnValue(t3);
    render(<PhoneBindBanner />);
    expect(await screen.findByTestId('phone-bind-banner')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '暂不' }));
    expect(JSON.parse(localStorage.getItem(dismissKey('uuid-player-1'))!)).toEqual({ count: 3, until: t3 + 30 * DAY_MS });
  });

  it('owns PhoneBindDialog and keeps the dialog mounted after bind succeeds so the 20-point grant confirmation stays visible', async () => {
    render(<PhoneBindBanner />);
    await screen.findByTestId('phone-bind-banner');
    fireEvent.click(screen.getByRole('button', { name: '立即绑定' }));

    fireEvent.change(await screen.findByLabelText('手机号（中国大陆 +86）'), { target: { value: '13800138000' } });
    fireEvent.click(screen.getByRole('button', { name: '获取验证码' }));
    await screen.findByText(/验证码已请求/);
    fireEvent.change(screen.getByLabelText('短信验证码'), { target: { value: '123456' } });
    fireEvent.change(screen.getByLabelText('当前账号密码'), { target: { value: 'secret-pw' } });
    fireEvent.click(screen.getByRole('button', { name: '确认绑定' }));

    expect(await screen.findByText('手机号绑定成功，已赠送20积分')).toBeInTheDocument();
    expect(screen.queryByTestId('phone-bind-banner')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '完成' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  });

  it('hides on smartbox:phone-bound only for matching identityKey', async () => {
    render(<PhoneBindBanner />);
    expect(await screen.findByTestId('phone-bind-banner')).toBeInTheDocument();

    act(() => {
      window.dispatchEvent(new CustomEvent('smartbox:phone-bound', { detail: { identityKey: 'other-user', masked_phone: '139****9000' } }));
    });
    expect(screen.getByTestId('phone-bind-banner')).toBeInTheDocument();

    act(() => {
      window.dispatchEvent(new CustomEvent('smartbox:phone-bound', { detail: { identityKey: 'uuid-player-1', masked_phone: '138****8000' } }));
    });
    expect(screen.queryByTestId('phone-bind-banner')).not.toBeInTheDocument();
  });

  it('aborts and ignores stale phoneStatus responses when identityKey or token changes', async () => {
    let finishFirst!: (value: { bound: false }) => void;
    vi.mocked(API.phoneStatus)
      .mockImplementationOnce(() => new Promise(resolve => { finishFirst = resolve; }))
      .mockResolvedValueOnce({ bound: true, masked_phone: '138****8000' })
      .mockResolvedValueOnce({ bound: false });

    const { rerender } = render(<PhoneBindBanner />);
    const firstSignal = vi.mocked(API.phoneStatus).mock.calls[0][1];

    // Token change within same identityKey
    auth.token = 'token-2';
    rerender(<PhoneBindBanner />);
    expect(firstSignal?.aborted).toBe(true);
    await act(async () => finishFirst({ bound: false }));
    expect(screen.queryByTestId('phone-bind-banner')).not.toBeInTheDocument();

    // identityKey change
    auth.identityKey = 'uuid-player-2';
    auth.user = { uuid: 'uuid-player-2', username: 'player2', is_admin: false };
    auth.token = 'token-3';
    rerender(<PhoneBindBanner />);
    expect(await screen.findByTestId('phone-bind-banner')).toBeInTheDocument();
  });

  it('degrades gracefully when localStorage throws', async () => {
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw new Error('blocked'); });
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('blocked'); });
    render(<PhoneBindBanner />);
    expect(await screen.findByTestId('phone-bind-banner')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '暂不' }));
    expect(screen.queryByTestId('phone-bind-banner')).not.toBeInTheDocument();
  });
});
