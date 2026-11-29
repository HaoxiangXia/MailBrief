// Applies the real migrations/0001_init.sql to the test D1 instance.
import { applyD1Migrations, env } from "cloudflare:test";

await applyD1Migrations(env.DB, env.TEST_MIGRATIONS);
