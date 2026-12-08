import { defineConfig } from '@playwright/test';
export default defineConfig({testDir:'.',testMatch:process.env.UPGRADE_SUITE==='smoke'?'upgrade-smoke.spec.mjs':'upgrade.spec.mjs',workers:1,retries:0,timeout:4*60*60*1000,reporter:[['./compact-reporter.mjs']],use:{headless:true,trace:'off',video:'off',screenshot:'off'}});
