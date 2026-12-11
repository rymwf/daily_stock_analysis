// GitHub performs the analysis and holds all provider and notification settings.
export default {
  async scheduled(controller, env) {
    const { TARGET_REPO, TARGET_REF, GH_DISPATCH_TOKEN } = env;
    if (!/^[\w.-]+\/[\w.-]+$/.test(TARGET_REPO) || !TARGET_REF || !GH_DISPATCH_TOKEN) {
      throw new Error("Configure TARGET_REPO, TARGET_REF and GH_DISPATCH_TOKEN");
    }

    // Retries must keep the original minute, even across midnight.
    const scheduled_for = new Date(controller.scheduledTime).toISOString().slice(0, 16) + "Z";
    const response = await fetch(
      `https://api.github.com/repos/${TARGET_REPO}/actions/workflows/00-daily-analysis.yml/dispatches`,
      {
        method: "POST",
        // Do not forward the token on redirects. The status check rejects 3xx.
        redirect: "manual",
        signal: AbortSignal.timeout(15000),
        headers: {
          "User-Agent": "dsa-daily-trigger",
          "Accept": "application/vnd.github+json",
          "Content-Type": "application/json",
          "X-GitHub-Api-Version": "2026-03-10",
          "Authorization": `Bearer ${GH_DISPATCH_TOKEN}`,
        },
        body: JSON.stringify({
          ref: TARGET_REF,
          inputs: { mode: "full", force_run: false, scheduled_for },
        }),
      },
    );
    if (!response.ok) {
      throw new Error(`GitHub workflow dispatch failed (HTTP ${response.status})`);
    }
    console.log(`GitHub accepted daily analysis for ${scheduled_for} (HTTP ${response.status})`);
  },
};
