// Users and collection-scoped roles (BSD §3.1, INFRASTRUCTURE §5.1). Idempotent: re-running updates
// roles and passwords. Run on the primary:
//   mongosh "<root url>" roles.js        (passwords from the files in SECRETS_DIR)
// The first run happens through the localhost exception, which only allows creating the root user;
// so this script creates root first, then authenticates as root for everything else.
const fs = require("fs");
const dir = process.env.SECRETS_DIR || "/run/secrets";
// provision.sh prepends `const SECRETS = {...}` on stdin; otherwise the files in SECRETS_DIR are read.
const secret = (name) =>
  typeof SECRETS !== "undefined" ? SECRETS[name] : fs.readFileSync(`${dir}/${name}`, "utf8").trim();

const admin = db.getSiblingDB("admin");
// The localhost exception allows createUser and nothing else (not even usersInfo), so just try it:
// it fails harmlessly once root exists.
try {
  admin.createUser({ user: "root", pwd: secret("mongo_root"), roles: ["root"] });
  print("created root");
} catch (e) {
  print("root exists");
}
admin.auth("root", secret("mongo_root"));

// Collection ownership (CLAUDE.md / BSD §3.1). A service only touches its own collections.
// `idempotency_*` and `locks_*` hold the state every replica must see when SHARED_STATE=mongo.
// `sessions`, `signin_states` and `mobile_codes` are the session service's (AUTH_MODE=suite); identity-svc creates their
// indexes at start-up in either mode, so apply this before starting a build that has them.
const OWN = {
  identity: ["accounts", "temp", "organisations", "auditlog", "locks_identity", "sessions", "signin_states",
             "mobile_codes"],
  catalog: ["product", "misc", "announcements", "locks_catalog"],
  inventory: ["storage", "history", "stock", "idempotency_inventory", "locks_inventory"],
  order: ["orders", "idempotency_order", "locks_order"],
};
const READ_ONLY_VIEWS = { catalog: ["xuser"] };
// FILE_STORE=gridfs: one GridFS bucket per file area, each two collections. catalog-svc writes originals to
// `files_incoming` and reads/removes processed images in `files_public`; media-worker reads and removes
// `files_incoming` and writes `files_public`; document-svc owns `files_protected` and the `files_meta` records.
const bucket = (name) => [`${name}.files`, `${name}.chunks`];
const FILES = {
  catalog: [...bucket("files_incoming"), ...bucket("files_public")],
  document: [...bucket("files_protected"), "files_meta"],
  media: [...bucket("files_incoming"), ...bucket("files_public")],
};

// Who keeps the schema (collections and validators, the view, indexes): MONGO_SCHEMA, as the services read it
// (provision.sh passes it as SCHEMA_MODE; run by hand, it is taken from the environment).
//   self (default)  each service builds its schema when it starts, so its role holds the schema rights too:
//                   createIndex and dropIndex on its collections, createCollection, collMod and
//                   listCollections on the database.
//   external        the schema step (svc_schema, cimh_common/schema_step.py) is the only one that changes the
//                   schema. A service role then holds data rights only; the services check at start, which
//                   needs find on the step's record (stores_schema) and listIndexes on their own collections.
// Changing the mode: run this script again with the new value (roles are updated in place), and with
// `external` run the schema step before the services start.
const MODE = typeof SCHEMA_MODE !== "undefined" ? SCHEMA_MODE : process.env.MONGO_SCHEMA || "self";
if (!["self", "external"].includes(MODE)) throw new Error(`MONGO_SCHEMA must be self or external, not ${MODE}`);
const EXTERNAL = MODE === "external";
const SCHEMA_RECORD = "stores_schema";
const DATA = ["find", "insert", "update", "remove", "listIndexes", "collStats", "changeStream",
              "bypassDocumentValidation"];
const INDEXES = ["createIndex", "dropIndex"];
const DATABASE_SCHEMA = ["createCollection", "collMod", "listCollections"];
const RW = EXTERNAL ? DATA : [...DATA, ...INDEXES];

function upsertRole(name, privileges, roles) {
  if (admin.getRole(name)) admin.updateRole(name, { privileges, roles });
  else admin.createRole({ role: name, privileges, roles });
}
function upsertUser(user, pwd, roles) {
  if (admin.getUser(user)) admin.updateUser(user, { pwd, roles });
  else admin.createUser({ user, pwd, roles });
}

// document-svc and media-worker use MongoDB only for files: their users are made when their password exists
// (secrets `mongo_svc_document`, `mongo_svc_media`), so installations on the file volume need neither.
for (const svc of Object.keys(FILES)) {
  if (svc in OWN) {
    OWN[svc] = [...OWN[svc], ...FILES[svc]];
    continue;
  }
  let known = true;
  try {
    known = Boolean(secret(`mongo_svc_${svc}`));
  } catch (e) {
    known = false;
  }
  if (known) OWN[svc] = FILES[svc];
  else print(`user svc_${svc}: skipped (no mongo_svc_${svc} secret; only needed with FILE_STORE=gridfs)`);
}

for (const [svc, colls] of Object.entries(OWN)) {
  const privileges = colls.map((c) => ({ resource: { db: "inventory", collection: c }, actions: RW }));
  for (const v of READ_ONLY_VIEWS[svc] || []) {
    privileges.push({ resource: { db: "inventory", collection: v }, actions: ["find"] });
  }
  // The schema step's record of what it applied, read at start in `external` mode.
  privileges.push({ resource: { db: "inventory", collection: SCHEMA_RECORD }, actions: ["find"] });
  // `self` only: createCollection / collMod for validators and the view, listCollections for the view check.
  if (!EXTERNAL) privileges.push({ resource: { db: "inventory", collection: "" }, actions: DATABASE_SCHEMA });
  upsertRole(`svc_${svc}`, privileges, []);
  upsertUser(`svc_${svc}`, secret(`mongo_svc_${svc}`), [{ role: `svc_${svc}`, db: "admin" }]);
  print(`user svc_${svc} (schema: ${MODE}): ${colls.join(", ")}`);
}

// The schema step: every schema right on the database, and only the data rights its work needs: its own
// record, and find + update on the collections whose data upgrades it runs (UPGRADED; add a collection here
// when a service's dbschema.py gains an upgrade on it). No remove, no dropCollection, no validation bypass.
// Its password is only for the one-shot `stores-schema-*` containers, never for a running service.
const UPGRADED = ["orders"];
upsertRole("svc_schema", [
  { resource: { db: "inventory", collection: "" }, actions: [...DATABASE_SCHEMA, ...INDEXES, "listIndexes"] },
  { resource: { db: "inventory", collection: SCHEMA_RECORD }, actions: ["find", "insert", "update"] },
  ...UPGRADED.map((c) => ({ resource: { db: "inventory", collection: c }, actions: ["find", "update"] })),
], []);
let schemaPassword;
try { schemaPassword = secret("mongo_svc_schema"); } catch (e) { schemaPassword = undefined; }
if (schemaPassword) {
  upsertUser("svc_schema", schemaPassword, [{ role: "svc_schema", db: "admin" }]);
  print("user svc_schema: the schema step");
} else {
  print("no mongo_svc_schema secret: role svc_schema made, user left as it is (run make-secrets.sh)");
}

upsertUser("svc_backup", secret("mongo_svc_backup"), [{ role: "backup", db: "admin" }, { role: "clusterMonitor", db: "admin" }]);
// mongodb-exporter (INFRASTRUCTURE §8): server and replica set status only, no data.
upsertUser("svc_monitor", secret("mongo_svc_monitor"), [{ role: "clusterMonitor", db: "admin" }]);
upsertUser("admin_ops", secret("mongo_admin_ops"), [{ role: "readAnyDatabase", db: "admin" }, { role: "clusterMonitor", db: "admin" }]);
print("users ready");
