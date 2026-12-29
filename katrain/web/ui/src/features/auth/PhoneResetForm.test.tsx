import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { API, ApiError } from '../../api';
import PhoneResetForm from './PhoneResetForm';
import * as AuthNotice from './AuthNotice';

const resetPasswordPhone = vi.fn();
const auth = { resetPasswordPhone, identityKey: null as string | null };
vi.mock('../../context/AuthContext', () => ({ useAuth: () => auth }));

const challenge = { challenge_id: 'reset-challenge', retry_after: 60, expires_in: 300, delivery: 'sent' as const };

beforeEach(() => {
  vi.restoreAllMocks();
  resetPasswordPhone.mockReset().mockResolvedValue(undefined);
  auth.identityKey = null;
  vi.spyOn(API, 'createPhoneChallenge').mockResolvedValue(challenge);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

const requestCode = async () => {
  fireEvent.change(screen.getByLabelText('手机号'), { target: { value: '13800138000' } });
  fireEvent.click(screen.getByRole('button', { name: '获取验证码' }));
  await waitFor(() => expect(API.createPhoneChallenge).toHaveBeenCalledOnce());
};

describe('PhoneResetForm', () => {
  it('shows the upfront password rule hint, toggles eye visibility, sends purpose=reset, submits and notifies via showAuthNotice by default', async () => {
    const noticeSpy = vi.spyOn(AuthNotice, 'showAuthNotice');
    const onSuccess = vi.fn();
    render(<PhoneResetForm onSuccess={onSuccess} onBack={vi.fn()} />);

    expect(screen.getByText('至少6位，且同时包含字母和数字')).toBeInTheDocument();

    const passwordInput = screen.getByLabelText('新密码');
    expect(passwordInput).toHaveAttribute('type', 'password');
    expect(passwordInput).toHaveAttribute('autocomplete', 'new-password');
    fireEvent.click(screen.getByRole('button', { name: '显示密码' }));
    expect(passwordInput).toHaveAttribute('type', 'text');
    fireEvent.click(screen.getByRole('button', { name: '隐藏密码' }));
    expect(passwordInput).toHaveAttribute('type', 'password');

    await requestCode();
    const sentPayload = vi.mocked(API.createPhoneChallenge).mock.calls[0][0];
    expect(sentPayload).toMatchObject({ phone: '13800138000', purpose: 'reset' });
    expect(sentPayload.flow_id).toMatch(/^[a-f0-9]{32}$/);

    fireEvent.change(screen.getByLabelText('验证码'), { target: { value: '123456' } });
    fireEvent.change(passwordInput, { target: { value: 'resetpass1' } });
    fireEvent.click(screen.getByRole('button', { name: '重置密码并登录' }));

    await waitFor(() => expect(resetPasswordPhone).toHaveBeenCalledWith(
      { challenge_id: 'reset-challenge', code: '123456', flow_id: sentPayload.flow_id, new_password: 'resetpass1' },
      expect.any(AbortSignal),
    ));
    await waitFor(() => expect(onSuccess).toHaveBeenCalledOnce());
    expect(noticeSpy).toHaveBeenCalledWith('密码已重置并登录');
  });

  it('rejects weak passwords client-side without calling resetPasswordPhone', async () => {
    render(<PhoneResetForm onSuccess={vi.fn()} onBack={vi.fn()} />);
    await requestCode();
    fireEvent.change(screen.getByLabelText('验证码'), { target: { value: '123456' } });
    fireEvent.change(screen.getByLabelText('新密码'), { target: { value: 'abcdef' } });
    fireEvent.click(screen.getByRole('button', { name: '重置密码并登录' }));
    expect(screen.getByRole('alert')).toHaveTextContent('密码至少6位，且需同时包含字母和数字');
    expect(resetPasswordPhone).not.toHaveBeenCalled();
  });

  it('retires proof with clear copy on challenge_invalid and requires a new code', async () => {
    resetPasswordPhone.mockRejectedValueOnce(new ApiError(400, 'safe', { code: 'challenge_invalid' }));
    render(<PhoneResetForm onSuccess={vi.fn()} onBack={vi.fn()} />);
    await requestCode();
    fireEvent.change(screen.getByLabelText('验证码'), { target: { value: '123456' } });
    fireEvent.change(screen.getByLabelText('新密码'), { target: { value: 'resetpass1' } });
    fireEvent.click(screen.getByRole('button', { name: '重置密码并登录' }));

    expect(await screen.findByRole('alert')).toHaveTextContent(/验证码|重置/);
    expect(resetPasswordPhone.mock.calls[0][1].aborted).toBe(true);
    expect(screen.getByLabelText('验证码')).toHaveValue('');
    expect(screen.getByLabelText('新密码')).toHaveValue('');
    expect(screen.getByRole('button', { name: '重置密码并登录' })).toBeDisabled();
  });

  it('calls onBack and aborts an in-flight reset request', async () => {
    resetPasswordPhone.mockImplementation(() => new Promise(() => {}));
    const onBack = vi.fn();
    render(<PhoneResetForm onSuccess={vi.fn()} onBack={onBack} />);
    await requestCode();
    fireEvent.change(screen.getByLabelText('验证码'), { target: { value: '123456' } });
    fireEvent.change(screen.getByLabelText('新密码'), { target: { value: 'resetpass1' } });
    fireEvent.click(screen.getByRole('button', { name: '重置密码并登录' }));
    fireEvent.click(screen.getByRole('button', { name: '返回登录' }));
    expect(resetPasswordPhone.mock.calls[0][1].aborted).toBe(true);
    expect(onBack).toHaveBeenCalledOnce();
  });

  it('handles otp_locked by showing lock message and disabling submit', async () => {
    resetPasswordPhone.mockRejectedValueOnce(new ApiError(429, 'safe', { code: 'otp_locked', retry_after: 120 }));
    render(<PhoneResetForm onSuccess={vi.fn()} onBack={vi.fn()} />);
    await requestCode();
    fireEvent.change(screen.getByLabelText('验证码'), { target: { value: '123456' } });
    fireEvent.change(screen.getByLabelText('新密码'), { target: { value: 'resetpass1' } });
    fireEvent.click(screen.getByRole('button', { name: '重置密码并登录' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('验证码错误次数过多');
    expect(screen.getByRole('button', { name: '重置密码并登录' })).toBeDisabled();
  });

  it('clears fields and ignores late responses on identityKey change', async () => {
    let resolve!: (value: typeof challenge) => void;
    vi.mocked(API.createPhoneChallenge).mockImplementation(() => new Promise(r => { resolve = r; }));
    const { rerender } = render(<PhoneResetForm onSuccess={vi.fn()} onBack={vi.fn()} />);
    fireEvent.change(screen.getByLabelText('手机号'), { target: { value: '13800138000' } });
    fireEvent.click(screen.getByRole('button', { name: '获取验证码' }));
    auth.identityKey = 'new-user';
    rerender(<PhoneResetForm onSuccess={vi.fn()} onBack={vi.fn()} />);
    expect(vi.mocked(API.createPhoneChallenge).mock.calls[0][1]?.aborted).toBe(true);
    await act(async () => resolve(challenge));
    expect(screen.getByLabelText('手机号')).toHaveValue('');
    expect(screen.getByLabelText('验证码')).toHaveValue('');
  });
});
