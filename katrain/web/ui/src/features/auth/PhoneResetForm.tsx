import { useEffect, useRef, useState } from 'react';
import { ChevronLeft } from 'lucide-react';
import { API, ApiError, type PhoneAuthErrorDetail, type PhoneChallenge } from '../../api';
import { useAuth } from '../../context/AuthContext';
import { useTranslation } from '../../hooks/useTranslation';
import AuthField from './AuthField';
import { showAuthNotice } from './AuthNotice';
import { newPasswordValid } from './namedSignupValidation';

const newFlow = () => Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
const normalizePhone = (value: string) => value.trim().replace(/^(?:\+86|0086)/, '');
const errorMessages: Record<string, [string, string]> = {
  invalid_phone: ['auth:otp_invalid_phone', '请输入中国大陆11位手机号'],
  invalid_code: ['auth:otp_invalid_code', '请输入正确的6位数字验证码'],
  challenge_invalid: ['auth:reset_challenge_invalid', '验证码无效或该手机号暂不支持重置，请重新获取'],
  challenge_expired: ['auth:otp_challenge_expired', '验证码已过期，请重新获取'],
  challenge_used: ['auth:otp_challenge_used', '验证码已使用，请重新获取'],
  sms_limited: ['auth:otp_sms_limited', '短信请求过于频繁，请稍后再试'],
  otp_locked: ['auth:otp_locked', '验证码错误次数过多，请稍后再试'],
  sms_unavailable: ['auth:otp_unavailable', '短信服务暂不可用，请稍后重试或使用账号密码登录'],
  sms_rejected: ['auth:otp_rejected', '短信发送被拒绝，请稍后重试或使用账号密码登录'],
  identity_changed: ['auth:otp_identity_changed', '登录身份已变化，请重新开始'],
  invalid_password: ['auth:new_password_invalid', '密码至少6位，且需同时包含字母和数字'],
  password_too_long: ['auth:password_too_long', '密码过长，请缩短'],
};

interface Props {
  onSuccess: () => void;
  onBack: () => void;
  onNotice?: (message: string) => void;
}

export default function PhoneResetForm({ onSuccess, onBack, onNotice = showAuthNotice }: Props) {
  const { t } = useTranslation();
  const { resetPasswordPhone, identityKey } = useAuth();
  const [phone, setPhone] = useState('');
  const [code, setCode] = useState('');
  const [password, setPassword] = useState('');
  const [challenge, setChallenge] = useState<PhoneChallenge | null>(null);
  const [sending, setSending] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const [retryAt, setRetryAt] = useState(0);
  const [expiresAt, setExpiresAt] = useState(0);
  const [lockAt, setLockAt] = useState(0);
  const [now, setNow] = useState(Date.now());
  const flow = useRef('');
  if (!flow.current) flow.current = newFlow();
  const revision = useRef(0);
  const controller = useRef<AbortController | null>(null);

  const reset = () => {
    revision.current += 1;
    controller.current?.abort();
    controller.current = null;
    flow.current = newFlow();
    setCode('');
    setPassword('');
    setChallenge(null);
    setError('');
    setSending(false);
    setSubmitting(false);
    setRetryAt(0);
    setExpiresAt(0);
    setLockAt(0);
  };
  const retireRequest = () => {
    revision.current += 1;
    controller.current?.abort();
    controller.current = null;
    setSending(false);
    setSubmitting(false);
  };
  const retireProof = (reason: string) => {
    retireRequest();
    setChallenge(null);
    setExpiresAt(0);
    setCode('');
    setPassword('');
    setError(reason);
  };

  useEffect(() => {
    reset();
    setPhone('');
    return () => {
      revision.current += 1;
      controller.current?.abort();
      flow.current = '';
    };
    // Each canonical identity owns its private fields and pending work.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [identityKey]);

  useEffect(() => {
    if (!retryAt && !expiresAt && !lockAt) return;
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [retryAt, expiresAt, lockAt]);

  useEffect(() => {
    if (!challenge || !expiresAt) return;
    const deadline = setTimeout(() => retireProof('challenge_expired'), Math.max(0, expiresAt - Date.now()));
    return () => clearTimeout(deadline);
    // Only a new proof/deadline replaces this timer; private input edits cannot extend it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [challenge, expiresAt]);

  const remaining = Math.max(0, Math.ceil((retryAt - now) / 1000));
  const expired = Boolean(challenge && expiresAt <= now);
  const locked = Math.max(0, Math.ceil((lockAt - now) / 1000));
  const phoneValid = /^1[0-9]{10}$/.test(normalizePhone(phone));

  const showError = (err: unknown) => {
    const detail = err instanceof ApiError ? err.detail as PhoneAuthErrorDetail | undefined : undefined;
    const name = detail?.code && errorMessages[detail.code] ? detail.code : 'sms_unavailable';
    setError(name);
    if (detail?.retry_after && Number.isFinite(detail.retry_after)) {
      if (name === 'otp_locked') setLockAt(Date.now() + Math.max(0, detail.retry_after) * 1000);
      else setRetryAt(Date.now() + Math.max(0, detail.retry_after) * 1000);
      setNow(Date.now());
    }
    if (['challenge_invalid', 'challenge_expired', 'challenge_used'].includes(name)) retireProof(name);
    if (name === 'identity_changed') {
      setPhone('');
      reset();
      onBack();
    }
  };

  const send = async () => {
    if (sending || submitting || remaining || locked) return;
    if (!phoneValid) { setError('invalid_phone'); return; }
    setError('');
    setSending(true);
    setChallenge(null);
    setCode('');
    setPassword('');
    setRetryAt(Date.now() + 60000);
    setNow(Date.now());
    const version = revision.current;
    const request = new AbortController();
    controller.current = request;
    const current = () => version === revision.current && !request.signal.aborted;
    try {
      const result = await API.createPhoneChallenge({ phone: normalizePhone(phone), purpose: 'reset', flow_id: flow.current }, request.signal);
      if (!current()) return;
      setChallenge(result);
      setRetryAt(Date.now() + result.retry_after * 1000);
      setExpiresAt(Date.now() + result.expires_in * 1000);
      setNow(Date.now());
    } catch (err) {
      if (current()) showError(err);
    } finally {
      if (current()) setSending(false);
    }
  };

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (submitting || sending || locked) return;
    if (!phoneValid) { setError('invalid_phone'); return; }
    if (!challenge || Date.now() >= expiresAt) { retireProof('challenge_expired'); return; }
    if (!/^[0-9]{6}$/.test(code)) { setError('invalid_code'); return; }
    if (!newPasswordValid(password)) {
      setError(new TextEncoder().encode(password).length > 72 ? 'password_too_long' : 'invalid_password');
      return;
    }
    setError('');
    setSubmitting(true);
    const version = revision.current;
    const request = new AbortController();
    controller.current = request;
    const current = () => version === revision.current && !request.signal.aborted;
    try {
      await resetPasswordPhone({ challenge_id: challenge.challenge_id, code, flow_id: flow.current, new_password: password }, request.signal);
      if (!current()) return;
      setPhone('');
      setCode('');
      setPassword('');
      setChallenge(null);
      onNotice?.(t('auth:reset_success', '密码已重置并登录'));
      onSuccess();
    } catch (err) {
      if (current()) showError(err);
    } finally {
      if (current()) setSubmitting(false);
    }
  };

  const message = errorMessages[error];
  const fieldError = (...names: string[]) => names.includes(error) && message ? t(...message) : undefined;
  const isFieldError = ['invalid_phone', 'invalid_code', 'invalid_password', 'password_too_long'].includes(error);

  return <>
    <form onSubmit={submit} noValidate data-step="reset">
      <div className="named-auth-fields">
        <AuthField
          autoFocus
          type="tel"
          autoComplete="tel-national"
          label={t('auth:phone_label', '手机号')}
          placeholder={t('auth:phone_placeholder', '中国大陆 +86')}
          value={phone}
          onChange={e => { reset(); setPhone(e.target.value); }}
          error={fieldError('invalid_phone')}
          maxLength={17}
        />
        <AuthField
          label={t('auth:code_label', '验证码')}
          placeholder={t('auth:code_placeholder', '6 位验证码')}
          value={code}
          autoComplete="one-time-code"
          inputMode="numeric"
          maxLength={6}
          pattern="[0-9]{6}"
          onChange={e => { if (/^[0-9]{0,6}$/.test(e.target.value)) { if (submitting) retireRequest(); setCode(e.target.value); setError(''); } }}
          error={fieldError('invalid_code')}
          action={<button type="button" className="named-auth-send" onClick={send} disabled={sending || submitting || remaining > 0 || locked > 0}>
            {sending ? t('auth:otp_sending', '发送中…') : remaining ? t('auth:otp_retry', '{seconds}秒后重发').replace('{seconds}', String(remaining)) : t('auth:otp_send', '获取验证码')}
          </button>}
        />
        <AuthField
          type="password"
          autoComplete="new-password"
          label={t('auth:password_new', '新密码')}
          placeholder={t('auth:new_password_placeholder', '设置登录密码')}
          value={password}
          onChange={e => { if (submitting) retireRequest(); setPassword(e.target.value); setError(''); }}
          error={fieldError('invalid_password', 'password_too_long')}
        />
        <p className="named-auth-context">{t('auth:new_password_hint', '至少6位，且同时包含字母和数字')}</p>
      </div>
      {message && !isFieldError && <p className="named-auth-message" role="alert">{t(...message).replace('{seconds}', String(locked))}</p>}
      {expired && error !== 'challenge_expired' && <p className="named-auth-message" role="alert">{t('auth:otp_challenge_expired', '验证码已过期，请重新获取')}</p>}
      {challenge?.delivery === 'unknown' && !error && !expired && <p className="named-auth-context" role="status">{t('auth:otp_unknown', '发送状态未确认；若收到验证码仍可验证。请等待冷却结束后再决定是否重发。')}</p>}
      <button type="submit" className="named-auth-primary" disabled={!challenge || sending || submitting || expired || locked > 0}>
        {submitting ? t('auth:reset_submitting', '重置中…') : t('auth:reset_submit', '重置密码并登录')}
      </button>
    </form>
    <div className="named-auth-footer">
      <button type="button" className="named-auth-text" onClick={() => { reset(); setPhone(''); onBack(); }}>
        <ChevronLeft aria-hidden="true" />
        {t('auth:reset_back_login', '返回登录')}
      </button>
    </div>
  </>;
}
