/**
 * First-run guidance above the composer.
 *
 * A blank session is the one moment a new visitor has no idea what this
 * assistant can do, so the card shows a short sample exchange and three
 * questions that map onto real product capabilities. Each question is sent
 * through the conversation service as if the visitor had typed it.
 *
 * Dismissal is remembered per browser so returning visitors see a clean
 * composer; the demo's visitor workspaces are disposable anyway.
 */
window.__ModuleLoader__.load({
  id: "@ai-trading-automation/dsh-onboarding",
  factory(require) {
    const React = require('react');
    const h = React.createElement;

    const STYLE_ID = 'ata-onboarding-style';
    const DISMISS_KEY = 'ata.onboarding.dismissed';

    const COPY = {
      zh: {
        title: '第一次用？看两轮示例就知道怎么问',
        lead: '你可以直接说人话，也可以让它跑完整流程：选股、分析个股、看组合、查历史研究。',
        sample: [
          ['帮我看看美股账户现在怎么样', '读取模拟组合与最新行情，回报持仓、盈亏和风险提示。'],
          ['分析一下 00700 腾讯', '进入固定分析流程：多角色研究、多空辩论、风控，最后给结论与仓位建议。'],
        ],
        chips: ['帮我看看美股账户', '分析一下 00700 腾讯', '2026-10-11 那轮美股研究结论'],
        copied: '已复制到剪贴板，粘贴到输入框发送即可。',
        foot: '演示限额：每个空间最多 32 次模型请求，一次把问题说完整更划算。纯模拟交易，不构成投资建议。',
        close: '收起引导',
      },
      en: {
        title: 'New here? Two examples are enough to start',
        lead: 'Ask in plain language, or let it run the full workflow: screening, single-stock research, portfolio review, past reports.',
        sample: [
          ['How is my U.S. portfolio doing?', 'Reads the paper portfolio and latest quotes, then reports holdings, P&L and risk notes.'],
          ['Analyse 00700 Tencent', 'Runs the fixed research workflow: multi-role research, bull/bear debate, risk review, then a decision.'],
        ],
        chips: ['How is my U.S. portfolio doing?', 'Analyse 00700 Tencent', 'Conclusions from the 2026-10-11 U.S. round'],
        copied: 'Copied to the clipboard. Paste it into the composer and send.',
        foot: 'Demo limit: 32 model requests per workspace, so ask once and ask fully. Paper trading only, not investment advice.',
        close: 'Hide this guidance',
      },
    };

    const CSS = [
      '.ata-onb{box-sizing:border-box;width:min(calc(var(--dsh-composer-card-max-width,720px) + 2 * var(--dsh-composer-side-clearance,16px)),100%);margin:0 auto 8px;padding:12px 14px;border:1px solid var(--dsw-alias-border-subtle,rgba(24,40,62,.12));border-radius:12px;background:var(--dsw-alias-bg-elevated,#fff);color:var(--dsw-alias-label-primary,#18283e);font-size:13px;line-height:1.55}',
      '.ata-onb-head{display:flex;align-items:center;gap:8px}',
      '.ata-onb-head strong{font-size:14px}',
      '.ata-onb-x{margin-left:auto;border:0;background:transparent;color:var(--dsw-alias-label-tertiary,#8492a6);font-size:16px;line-height:1;cursor:pointer;padding:2px 4px;border-radius:6px}',
      '.ata-onb-lead{margin:6px 0 10px;color:var(--dsw-alias-label-secondary,#4b5c73)}',
      '.ata-onb-turn{margin:0 0 8px;padding:0 0 0 10px;border-left:2px solid var(--dsw-alias-interactive-bg-hover,rgba(24,79,174,.18))}',
      '.ata-onb-q{font-weight:600}',
      '.ata-onb-a{color:var(--dsw-alias-label-secondary,#4b5c73)}',
      '.ata-onb-actions{display:flex;flex-wrap:wrap;gap:8px;margin:10px 0 6px}',
      '.ata-onb-chip{border:1px solid var(--dsw-alias-border-subtle,rgba(24,79,174,.25));background:var(--dsw-alias-interactive-bg-hover,rgba(24,79,174,.06));color:inherit;font:inherit;padding:5px 10px;border-radius:999px;cursor:pointer}',
      '.ata-onb-chip:hover{border-color:var(--dsw-alias-border-strong,rgba(24,79,174,.5))}',
      '.ata-onb-note{margin:4px 0 0;color:var(--dsw-alias-label-tertiary,#8492a6)}',
      '.ata-onb-foot{margin:6px 0 0;color:var(--dsw-alias-label-tertiary,#8492a6);font-size:12px}',
    ].join('');

    function dictionary() {
      const tag = (document.documentElement.lang || navigator.language || 'zh').toLowerCase();
      return tag.startsWith('en') ? COPY.en : COPY.zh;
    }

    function dismissed() {
      try { return window.localStorage.getItem(DISMISS_KEY) === '1'; } catch { return false; }
    }

    function Onboarding({ ask }) {
      const [hidden, setHidden] = React.useState(dismissed);
      const [note, setNote] = React.useState('');
      if (hidden) return null;
      const c = dictionary();
      const hide = () => {
        setHidden(true);
        try { window.localStorage.setItem(DISMISS_KEY, '1'); } catch { /* private mode */ }
      };
      const choose = async text => {
        setNote('');
        let sent = false;
        try { sent = (await ask(text)) === true; } catch { sent = false; }
        if (sent) { hide(); return; }
        try { void navigator.clipboard?.writeText(text); } catch { /* clipboard blocked */ }
        setNote(c.copied);
      };
      return h('div', { className: 'ata-onb', 'data-ata-onboarding': '' },
        h('div', { className: 'ata-onb-head' },
          h('strong', null, c.title),
          h('button', { type: 'button', className: 'ata-onb-x', title: c.close, 'aria-label': c.close, onClick: hide }, '\u00d7')),
        h('p', { className: 'ata-onb-lead' }, c.lead),
        c.sample.map(([q, a], index) => h('div', { key: index, className: 'ata-onb-turn' },
          h('div', { className: 'ata-onb-q' }, q),
          h('div', { className: 'ata-onb-a' }, a))),
        h('div', { className: 'ata-onb-actions' },
          c.chips.map(text => h('button', {
            key: text, type: 'button', className: 'ata-onb-chip', onClick: () => choose(text),
          }, text))),
        note ? h('p', { className: 'ata-onb-note' }, note) : null,
        h('p', { className: 'ata-onb-foot' }, c.foot));
    }

    return {
      inject: ['slots', 'sessions', 'conversation'],
      apply(ctx) {
        ctx.effect(() => {
          if (document.getElementById(STYLE_ID)) return () => {};
          const tag = document.createElement('style');
          tag.id = STYLE_ID;
          tag.dataset.plugin = '@ai-trading-automation/dsh-onboarding';
          tag.textContent = CSS;
          document.head.appendChild(tag);
          return () => { tag.remove(); };
        }, 'ata onboarding styles');

        // Composer submissions are session-addressed. `sessions.using` is the
        // documented way to reach a Session's binding: its `ctx` is the scope the
        // conversation input facade expects, so setDraft + submit behave exactly
        // like typing the question and pressing Enter.
        const fill = (scope, text) => {
          const conversation = scope && typeof scope.get === 'function' ? scope.get('conversation') : ctx.conversation;
          const input = conversation && conversation.input && typeof conversation.input.for === 'function'
            ? conversation.input.for(scope)
            : undefined;
          if (!input || typeof input.setDraft !== 'function' || typeof input.submit !== 'function') return false;
          input.setDraft(text);
          input.submit('queue', 'click');
          return true;
        };

        const ask = (sessionId, text) => new Promise(resolve => {
          let settled = false;
          const done = ok => { if (!settled) { settled = true; resolve(ok === true); } };
          const timer = setTimeout(() => done(false), 4000);
          const finish = ok => { clearTimeout(timer); done(ok); };
          try {
            if (sessionId === undefined || sessionId === null) { finish(false); return; }
            const sessions = ctx.sessions;
            if (sessions && typeof sessions.using === 'function') {
              Promise.resolve(sessions.using(sessionId, { source: 'onboarding' }, reference => {
                const scope = reference && reference.binding ? reference.binding.ctx : undefined;
                return finish(scope ? fill(scope, text) : false);
              })).catch(() => finish(false));
              return;
            }
            if (sessions && typeof sessions.scope === 'function') {
              const scope = sessions.scope(sessionId);
              finish(scope ? fill(scope, text) : false);
              return;
            }
            finish(false);
          } catch {
            finish(false);
          }
        });

        ctx.slots.inject('conversation.input.dock', () => ctx.slots.register({
          name: 'conversation.input.dock',
          id: 'ata-onboarding',
          order: 40,
        }, props => h(Onboarding, {
          ask: text => ask(props && props.session ? props.session.sessionId : undefined, text),
        })));
      },
    };
  },
});
