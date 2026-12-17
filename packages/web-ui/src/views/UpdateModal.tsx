import { useEffect, useState } from 'preact/hooks';
import { native, post } from '../native';
import { Modal, Notice } from '../ui';

export interface UpdateCheck {
  status: 'ok' | 'offline' | 'error' | 'rate_limited';
  current_version: string;
  latest_version: string | null;
  update_available: boolean;
  deployment_mode: string;
  release_notes?: string;
  release_url?: string;
  sha256_status: string;
  asset: { name: string; size: number } | null;
}

const statusText = { offline: '暂时无法连接 GitHub。', error: 'GitHub 版本信息不可用。', rate_limited: 'GitHub 已限制请求，请稍后重试。' };

export default function UpdateModal({ info, checking, error, recheck, close }: {
  info?: UpdateCheck; checking: boolean; error: string; recheck: () => void; close: () => void;
}) {
  const [applying, setApplying] = useState(false);
  const [progress, setProgress] = useState('');
  const [issue, setIssue] = useState('');
  useEffect(() => {
    if (!applying) return;
    function result(event: Event) {
      const detail = (event as CustomEvent).detail;
      if (detail?.status === 'error' || detail?.status === 'cancelled') {
        setApplying(false);
        setProgress('');
        if (detail.status === 'error') setIssue(detail.message || '未能安装更新。');
      } else if (detail?.status === 'working') setProgress('正在下载并校验更新…');
    }
    function report(event: Event) {
      const detail = (event as CustomEvent).detail;
      if (detail?.stage === 'downloading' && Number.isFinite(detail.percent))
        setProgress(`正在下载 · ${detail.percent}%`);
      if (detail?.stage === 'verifying') setProgress('正在计算 SHA-256…');
      if (detail?.stage === 'verified') setProgress('Hub 的 SHA-256 校验已通过，桌面端正在复核…');
    }
    window.addEventListener('hyperade:update-status', result);
    window.addEventListener('system.update_progress', report);
    const timer = setTimeout(() => {
      setProgress('');
      setApplying(false);
      setIssue('未收到桌面端结果，请检查桌面端是否仍在处理。');
    }, 290_000);
    try { post('apply_update:' + info?.latest_version); }
    catch { setApplying(false); setIssue('无法联系桌面端。'); }
    return () => {
      clearTimeout(timer);
      window.removeEventListener('hyperade:update-status', result);
      window.removeEventListener('system.update_progress', report);
    };
  }, [applying, info?.latest_version]);

  const source = info?.deployment_mode.startsWith('source');
  const update = info?.update_available;
  const applicable = native && update && !!info.asset && info.sha256_status === 'manifest_available' &&
    (info.deployment_mode === 'installer' || info.deployment_mode === 'portable');
  const safeRelease = info?.release_url && /^https:\/\/github\.com\/M47E1\/HyperADE\/releases\/tag\/[A-Za-z0-9.+%_-]+$/.test(info.release_url);
  return <Modal title="检查更新" close={close} busy={applying}>
    <div class="stack">
      <div class="update-versions">
        <div class="update-tile"><small>当前版本</small><strong>{info?.current_version ?? '—'}</strong></div>
        <div class="update-tile"><small>最新版本</small><strong>{info?.latest_version ?? '—'}</strong></div>
      </div>
      {checking && <Notice>正在检查 GitHub Releases…</Notice>}
      {info?.status === 'ok' && !update && <Notice>当前已是最新版本。</Notice>}
      {info && info.status !== 'ok' && <Notice>{statusText[info.status]}</Notice>}
      {(error || issue) && <Notice error>{issue || error}</Notice>}
      {update && info?.release_notes && <div class="update-notes update-tile">{info.release_notes}</div>}
      {update && <div class="update-tile row spread wrap"><span>SHA-256</span>
        <span>{progress || (info?.sha256_status === 'manifest_available' ? '清单可用 · 尚未校验'
          : source ? '源码模式，不替换二进制' : '缺少匹配资产或校验清单')}</span></div>}
      {update && source && <p class="muted">{info?.deployment_mode === 'source_dirty'
        ? '工作区有改动或无法确认干净状态。保留现有文件，整理改动后再手动更新。'
        : '源码模式不自动改写仓库。确认工作区干净、上游正确后，手动执行 git pull --ff-only 并重新构建。'}</p>}
      {update && info?.asset && !native && <p class="muted">请在 Windows 桌面端完成校验并安装。</p>}
      <div class="row wrap">
        <button type="button" disabled={checking || applying} onClick={() => { setIssue(''); recheck(); }}>重新检查</button>
        {applicable && <button type="button" class="primary" disabled={checking || applying} onClick={() => {
          setIssue(''); setProgress('等待桌面端确认…'); setApplying(true);
        }}>一键更新</button>}
        {safeRelease && <a href={info.release_url} target="_blank" rel="noreferrer noopener">发布页 ↗</a>}
      </div>
    </div>
  </Modal>;
}
