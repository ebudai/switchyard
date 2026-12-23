"""Provider fallback status strip, alert banner, ticket provenance, and cross-model warning (SYRD-1025)."""

from __future__ import annotations

STYLE_PROVIDER_FALLBACK = """    .role-providers-strip {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      align-items: center;
      margin-bottom: 10px;
      font-size: 12px;
    }
    .role-provider-chip {
      display: inline-flex;
      gap: 5px;
      align-items: center;
      padding: 2px 8px;
      border-radius: 999px;
      border: 1px solid rgba(128, 128, 128, 0.35);
      background: rgba(128, 128, 128, 0.08);
    }
    .role-provider-chip.is-fallback {
      border-color: #d97706;
      background: rgba(217, 119, 6, 0.16);
      font-weight: 600;
    }
    .detail-provider-record {
      font-size: 12px;
    }
"""

MARKUP_PROVIDER_FALLBACK = """        <div id="providerFallbackBanner" class="alert alert-blocked" role="alert" hidden></div>
        <div id="roleProvidersStrip" class="role-providers-strip" aria-label="Role providers" hidden></div>
"""

SCRIPT_PROVIDER_FALLBACK = """    function formatProviderTarget(runtime, model) {
      return model ? `${runtime} / ${model}` : (runtime || '');
    }

    function crossModelAlerts(ticket) {
      const record = ticket && ticket.provider_record;
      if (!record || !record.cross_model_fallback || !(record.cross_model_flags || []).length) {
        return [];
      }
      const parts = record.cross_model_flags.map((flag) => {
        const rev = formatProviderTarget(flag.review_runtime, flag.review_model);
        const fb = formatProviderTarget(flag.fallback_runtime, flag.fallback_model);
        const via = flag.source === 'complexity'
          ? `complexity-selected model (${fb}, family ${flag.model_family})`
          : `fallback ${flag.fallback_index} (${fb}, family ${flag.model_family})`;
        return `${flag.role} ran on ${via} ` +
          `matching review role ${flag.review_role} (${rev}, stage ${flag.review_stage})`;
      });
      const hasFallback = record.cross_model_flags.some((f) => f.source !== 'complexity');
      return [{
        kind: 'blocked',
        title: hasFallback ? 'Same-family fallback' : 'Same-family complexity model',
        text: `${parts.join('; ')}. Reassign the review if cross-model independence is needed.`,
      }];
    }

    function providerRecordLines(record) {
      if (!record) return [];
      const lines = [];
      const prov = record.commit_provenance;
      if (prov && prov.commit_hash) {
        const where = prov.provider_mode === 'fallback'
          ? `fallback ${prov.fallback_index} (${prov.fallback_reason || 'provider_quota_hold'})`
          : 'primary';
        lines.push(
          `Commit provenance: ${String(prov.commit_hash).slice(0, 12)} by ${prov.role} on ` +
          `${formatProviderTarget(prov.runtime, prov.model)} (${where})`
        );
      }
      const sessions = record.sessions || [];
      if (sessions.length) {
        const items = sessions.map((s) => {
          const mode = s.provider_mode === 'fallback'
            ? `fallback ${s.fallback_index}${s.fallback_reason ? ': ' + s.fallback_reason : ''}`
            : 'primary';
          return `${s.role} (${formatProviderTarget(s.runtime, s.model)}, ${mode})`;
        });
        lines.push(`Provider sessions: ${items.join('; ')}`);
      }
      return lines;
    }

    async function refreshProviderFallbacks() {
      const banner = document.getElementById('providerFallbackBanner');
      const strip = document.getElementById('roleProvidersStrip');
      if (!banner || !strip) return;
      let status;
      try {
        const response = await fetch('/api/provider-fallbacks', { cache: 'no-store' });
        if (!response.ok) return;
        status = await response.json();
      } catch (error) {
        return;
      }
      const active = (status && status.active) || [];
      if (active.length) {
        const title = document.createElement('strong');
        title.textContent = active.length === 1 ? 'Provider fallback active' : `${active.length} provider fallbacks active`;
        const body = document.createElement('div');
        body.textContent = active.map((fb) => {
          const target = formatProviderTarget(fb.fallback_runtime, fb.fallback_model);
          const primary = formatProviderTarget(fb.primary_runtime, fb.primary_model);
          const until = fb.until ? ` until ${fb.until}` : '';
          const lvlSrc = fb.fallback_level_source === 'ticket_complexity'
            ? ' from ticket complexity'
            : (fb.fallback_level_source === 'role_level' ? ' from role level' : '');
          const lvl = fb.fallback_level != null ? `, level ${fb.fallback_level}${lvlSrc}` : '';
          const note = fb.primary_hold_cleared ? ' (primary hold cleared; returns on next fresh session)' : '';
          return `${fb.role}: fallback ${fb.fallback_index} (${target}${lvl}; primary ${primary}, ` +
            `${fb.reason || 'provider_quota_hold'}${until})${note}`;
        }).join(' | ');
        banner.replaceChildren(title, body);
        banner.hidden = false;
      } else {
        banner.hidden = true;
        banner.replaceChildren();
      }
      const roles = (status && status.roles) || [];
      if (roles.length) {
        const label = document.createElement('strong');
        label.textContent = 'Role providers:';
        const nodes = [label];
        roles.forEach((entry) => {
          const chip = document.createElement('span');
          const isFallback = entry.mode === 'fallback';
          chip.className = isFallback ? 'role-provider-chip is-fallback' : 'role-provider-chip';
          chip.dataset.roleProvider = entry.role;
          chip.dataset.providerMode = entry.mode;
          const target = formatProviderTarget(entry.active_runtime, entry.active_model);
          const modeLabel = isFallback
            ? `fallback ${entry.fallback_index} (${entry.reason || 'provider_quota_hold'})`
            : 'primary';
          chip.textContent = `${entry.role}: ${target} [${modeLabel}]`;
          if (isFallback && entry.until) {
            chip.title = `Primary ${formatProviderTarget(entry.primary_runtime, entry.primary_model)} held until ${entry.until}`;
          }
          nodes.push(chip);
        });
        strip.replaceChildren(...nodes);
        strip.hidden = false;
      } else {
        strip.hidden = true;
        strip.replaceChildren();
      }
    }

    function setupProviderFallbacks() {
      if (!document.getElementById('roleProvidersStrip')) return;
      refreshProviderFallbacks();
      setInterval(refreshProviderFallbacks, 15000);
    }
    setupProviderFallbacks();
"""
