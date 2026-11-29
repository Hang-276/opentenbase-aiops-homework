function showLockEvidence(container, diagnosis) {
  container.replaceChildren();
  const sample = diagnosis.observation || {};
  function add(parent, tag, text) {
    const node = document.createElement(tag);
    node.textContent = text;
    parent.append(node);
    return node;
  }
  function section(title) {
    add(container, 'h3', title);
    return add(container, 'ul', '');
  }
  if (diagnosis.model_error) add(container, 'p', '模型诊断码　' + diagnosis.model_error);
  if (sample.error) add(container, 'p', '观测错误　' + sample.error);
  if (sample.observed_at && !sample.error) {
    const locks = section('会话与锁');
    if (sample.target_pid) add(locks, 'li', '目标 PID ' + sample.target_pid + ' · ' + sample.target_state);
    const event = [sample.wait_event_type, sample.wait_event].filter(Boolean).join(' / ');
    if (event) add(locks, 'li', '等待事件　' + event);
    for (const lock of sample.waiting_locks) {
      const object = lock.relation ? ' · 关系 OID ' + lock.relation :
                     lock.transactionid ? ' · 事务 ' + lock.transactionid : '';
      add(locks, 'li', '未获锁　' + lock.locktype + ' / ' + lock.mode + object);
    }
    for (const blocker of sample.blocking_sessions) {
      const parts = ['当前阻塞 PID ' + blocker.pid, blocker.application_name, blocker.state];
      if (blocker.xact_age_seconds != null) parts.push('事务已开启 ' + blocker.xact_age_seconds + ' 秒');
      add(locks, 'li', parts.filter(Boolean).join(' · '));
    }
    if (!sample.waiting_locks.length && !sample.blocking_sessions.length)
      add(locks, 'li', '本次采样未发现等待锁或阻塞会话。');
  }
  if (diagnosis.matched_runbooks?.length) {
    const cards = section('库内匹配的运维知识');
    for (const card of diagnosis.matched_runbooks) {
      const entry = add(cards, 'li', '');
      add(entry, 'strong', card.code + ' · ' + card.title);
      if (diagnosis.runbook_codes?.includes(card.code)) add(entry, 'small', '　模型已引用');
      add(entry, 'div', card.guidance);
      const link = add(entry, 'a', '官方资料');
      try {
        const url = new URL(card.reference);
        if (url.protocol === 'https:' && ['www.postgresql.org','docs.opentenbase.org'].includes(url.hostname)) {
          link.href = url.href;
          link.target = '_blank';
          link.rel = 'noopener noreferrer';
        }
      } catch {}
    }
  }
  if (diagnosis.next_steps?.length) {
    add(container, 'h3', '下一步处置');
    const steps = add(container, 'ol', '');
    for (const text of diagnosis.next_steps) add(steps, 'li', text);
  }
}
