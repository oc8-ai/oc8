# WordPress: an agent that works on your site

The `wordpress` capa lets an agent work on a self-hosted WordPress site: it
reads posts, pages, media, comments, users, menus, plugins, themes and
settings, drafts and edits content, and — only when you allow it — publishes,
replies to comments and changes the site itself.

This page covers the setup, the four presets, what the generic tools reach,
what is blocked or hidden, and the limits.

---

## What you get

- **A login type, "WordPress site"**: the site address, a username and an
  application password, kept in oc8's secret store. One login is one site.
- **39 tools**, usable on any run (chat, schedule, delegation, flow):

  | Area | Tools |
  |------|-------|
  | Site | `wordpress_site_info`, `wordpress_search` |
  | Posts and pages | `wordpress_list_posts`, `wordpress_get_post`, `wordpress_create_post`, `wordpress_update_post`, `wordpress_publish_post`, `wordpress_update_published_post`, `wordpress_delete_post` |
  | Media | `wordpress_list_media`, `wordpress_upload_media`, `wordpress_update_media`, `wordpress_delete_media` |
  | Comments | `wordpress_list_comments`, `wordpress_moderate_comment`, `wordpress_reply_comment`, `wordpress_delete_comment` |
  | Categories and tags | `wordpress_list_terms`, `wordpress_create_term`, `wordpress_update_term`, `wordpress_delete_term` |
  | Users | `wordpress_list_users`, `wordpress_create_user`, `wordpress_update_user`, `wordpress_delete_user` |
  | Menus | `wordpress_list_menus`, `wordpress_update_menu_item` |
  | Plugins and themes | `wordpress_list_plugins`, `wordpress_install_plugin`, `wordpress_activate_plugin`, `wordpress_deactivate_plugin`, `wordpress_delete_plugin`, `wordpress_list_themes`, `wordpress_activate_theme` |
  | Settings | `wordpress_get_settings`, `wordpress_update_settings` |
  | Any REST route | `wordpress_api_get`, `wordpress_api_write`, `wordpress_api_delete` |

## Set it up

1. **Create a dedicated user** in WordPress. Its role is the ceiling of what
   the agent can ever do: **Editor** for work on content, **Administrator**
   only when the agent should administer the site (users, plugins, themes,
   settings). The menu tools also need an **Administrator** login: WordPress
   lets only users who may edit theme options change menus, so an Editor login
   gets "not allowed" from them.
2. **Create an application password.** Users → Profile → Application
   Passwords: add one named `oc8` and copy it. (WordPress offers application
   passwords over HTTPS, and not at all if a security plugin switches them
   off.)
3. **In oc8**: Capas → install and enable **WordPress** → setup: add a login
   with the site URL (such as `https://www.example.com`, without
   `/wp-admin`), the username and the application password. **Save & test**
   reads the user the login belongs to and changes nothing.
4. **Give an agent the site**: on the agent's **Tools & Access** allow the
   WordPress tools with this login as its fixed login, and set what it may do
   in **Was darf er?** (below).

## Choose a preset

| Preset | What the agent may do |
|--------|-----------------------|
| **Read only** | Look at everything, change nothing, publish nothing. |
| **Content drafts** (recommended) | Writes and edits drafts, uploads and describes media, manages categories and tags and moderates comments on its own. Publishing, editing live posts, replying to comments and every delete wait for a person to approve. Never touches users, menus, plugins, themes, settings or the generic write and delete tools. |
| **Editor with approval** | Reads freely; every change to posts, pages, media, comments, categories, tags and menus waits for approval. Never touches users, plugins, themes, settings or the generic tools. |
| **Site administration with approval** | Reaches every tool, and every change waits for approval. Use it with an Administrator login only. |

Content tools never publish: `wordpress_create_post` and
`wordpress_update_post` work on drafts only. `wordpress_publish_post`
publishes or schedules a post, and `wordpress_update_published_post` edits a
post that is live or scheduled. That split is what lets "Content drafts" let
drafting run freely and hold only the step that reaches readers.

### With the "Selbstständig" setting

If you give an agent the basic setting **Selbstständig**, oc8 proposes a rule
you can keep or delete: publishing, editing live posts, replying to comments,
editing a menu item and the generic write still need approval. Deletes and administrative changes
(users, plugins, themes, settings) always need approval.

## What the generic tools reach

`wordpress_api_get`, `wordpress_api_write` and `wordpress_api_delete` reach any
REST route of the site, including those of plugins such as WooCommerce. That
is deliberate: the dedicated tools cover WordPress core, the generic ones
cover the rest. Guard rails around them:

- **Blocked for every tool:** application passwords, the plugin and theme
  editors, and the `/batch` route.
- **Refused by the generic write and delete tools:** `/wp/v2/users`,
  `/wp/v2/plugins`, `/wp/v2/themes` and `/wp/v2/settings`. Those have their own
  tools, so each can be approved on its own.
- **No passwords in generic bodies:** a request body may not carry a password
  key.

## What is redacted or never done

- Secret-looking values are redacted from everything the agent reads, at any
  depth. A field counts as secret when a word of its name is `password`,
  `passwd`, `pass`, `pwd`, `passphrase`, `secret`, `token`, `signature`,
  `credential(s)` or `salt`, or when its name is a `…_key` such as `api_key`,
  `license_key`, `auth_key`, `access_key` or `consumer_key`. Plain `key`,
  `meta_key`, `slug` and `id` are kept. In settings lists that name a field in
  `id`, `key`, `name` or `slug` and carry it in `value` (WooCommerce
  settings and options), the `value` of a secret-looking name is redacted.
  A secret stored under a name that matches none of these is not recognised,
  so give an agent that may read plugin settings a login without access to
  them where you can.
- The comment tools never return a commenter's email address, IP address or
  browser (user agent). The generic `wordpress_api_get` returns what
  WordPress returns for the route it reads.
- The category and tag tools do not reach menus, and the post tools do not
  reach menu items: menus change only through the menu tools.
- `wordpress_create_user` never takes a password. The new person sets one
  with "Lost your password?" on the login page.
- `wordpress_install_plugin` installs a plugin **inactive**. Activating it is
  a separate step (`wordpress_activate_plugin`) that needs its own approval
  in the approval presets.

## Limits

- **Self-hosted WordPress only**: WordPress 5.6 or newer (menus need 5.9 or
  newer). WordPress.com sites are not supported.
- **One site per agent**: one login is one site.
- **No trigger yet**: the capa brings tools, not a trigger that starts an
  agent when something happens on the site.
- **Theme activation** works only where a plugin adds that route; WordPress
  core does not offer it.
