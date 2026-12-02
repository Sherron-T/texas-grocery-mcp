# 🛒 Texas Grocery MCP

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![CI](https://github.com/nick-pape/texas-grocery-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/nick-pape/texas-grocery-mcp/actions/workflows/ci.yml)

> 🤖 Let AI do your grocery shopping! An MCP server that connects Claude to H-E-B grocery stores.

**Search products, manage your cart, clip coupons, and more — all through natural conversation.**

⚠️ This project is **not affiliated with H-E-B**. It uses unofficial web APIs and browser automation against HEB.com; use responsibly and ensure your usage complies with applicable terms and laws.

> **Maintained fork.** This is an actively-maintained fork of [`mgwalkerjr95/texas-grocery-mcp`](https://github.com/mgwalkerjr95/texas-grocery-mcp). The upstream repo appears unmaintained (no commits since February 2026, open issues unaddressed), so this fork carries fixes (including self-healing of GraphQL persisted-query hashes that auto-recover when H-E-B rotates them) and is where ongoing development happens. Issues and PRs are welcome here.

---

## ✨ Features

| Feature | Description |
|---------|-------------|
| 🏪 **Store Search** | Find HEB stores by address or zip code |
| 🔍 **Product Search** | Rank recipe matches by ingredient, package size, price, and store availability |
| 🛒 **Cart Management** | Add recipe ingredients in batches and verify quantities in the cart |
| 📋 **Product Details** | Ingredients, nutrition facts, allergens, warnings |
| 🧾 **Recipe Shopping Plans** | Pickup quantities, aisle groups, optional substitutes, and matched coupons |
| 🕘 **Shopping History** | Save completed lists, reuse a week, and compare ingredient, quantity, and product changes |
| 🎟️ **Digital Coupons** | List, search, and clip coupons to save money |
| 🔄 **Auto Session Refresh** | Handles bot detection automatically (~15 seconds) |

---

## 📦 Installation

### Quick Start

```bash
pip install git+https://github.com/nick-pape/texas-grocery-mcp.git
```

> This fork installs from git (it is not on PyPI). The `texas-grocery-mcp` package on PyPI is the original, unmaintained project.

### Full Installation (Recommended) 🚀

```bash
pip install "texas-grocery-mcp[browser] @ git+https://github.com/nick-pape/texas-grocery-mcp.git"
playwright install chromium
```

This enables **fast auto-refresh** (~15 seconds) using an embedded browser.

### Prerequisites

Claude Desktop can use the Playwright MCP connector to shop on the official H‑E‑B website when the grocery connector can't reach the cart. The example below launches Playwright MCP via `npx`.

---

## ⚙️ Configuration

### Claude Desktop

Merge these entries into `mcpServers` in `~/Library/Application Support/Claude/claude_desktop_config.json`. Replace the paths with the full paths to `npx`, `uv`, and this checkout. Restart Claude Desktop after changing its config.

```json
{
  "mcpServers": {
    "playwright": {
      "command": "/opt/homebrew/bin/npx",
      "args": ["-y", "@playwright/mcp@latest"]
    },
    "heb": {
      "command": "/opt/homebrew/bin/uv",
      "args": ["run", "--directory", "/absolute/path/to/texas-grocery-mcp", "--extra", "browser", "texas-grocery-mcp"],
      "env": {
        "HEB_DEFAULT_STORE": "808",
        "AUTO_REFRESH_ENABLED": "false",
        "HASH_SELF_HEAL_ENABLED": "false",
        "REESE84_KEEPWARM_INTERVAL_S": "0"
      }
    }
  }
}
```

### Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `HEB_DEFAULT_STORE` | Default store ID | None |
| `REDIS_URL` | Redis cache URL | None (in-memory) |
| `LOG_LEVEL` | Logging level | INFO |

---

## 🎯 Usage Examples

### Shopping from a cookbook in Claude

Attach the cookbook in Claude Desktop, enable the `heb` and `playwright` connectors, and send a request like this.

> Use the attached cookbook to shop for the lemon chicken and chickpea salad for four people. Skip salt, pepper, and olive oil. Combine quantities across both recipes and add the available ingredients to my H‑E‑B Melissa cart. Proceed with the cart adds. Show what was added, anything you couldn't add, and the store aisle or section when available. Leave checkout to me.

Claude reads the cookbook and sends ingredient search terms to H‑E‑B. Give it recipe names or page numbers, the serving count, and any pantry staples it can skip. If Claude opens a separate Playwright browser, sign in at H‑E‑B in that window when prompted and tell Claude to continue. If Claude Desktop prompts for tool approval, use its approval control for the tools you want Claude to run automatically.

Claude uses `shopping_plan` to show up to three product candidates per ingredient. Strong matches include an explicit recommendation. Ambiguous matches stay choices for you. For allergy and dietary filtering, provide the restriction list with each applicable ingredient or as plan-wide preferences. Missing ingredient or dietary evidence leaves the product for review. H‑E‑B locations appear in the in-store aisle view only when supplied for the selected store.

Alternatives remain off unless you enable `allow_substitutions`. Coupon matching is on by default, and clipping happens only when requested through `clip_matched_coupons`. After finishing a pickup or store trip, save the completed list with `shopping_history_save`. Find saved lists with `shopping_history_list`, retrieve one to repeat it with `shopping_history_get`, or compare ingredients, quantities, and selected products with `shopping_history_compare`.

Open your [H‑E‑B cart](https://www.heb.com/cart) to review it and select Curbside when you're ready. For in-store shopping, use the aisle or section in Claude's summary or open the product page with Melissa selected. The [Melissa store page](https://www.heb.com/heb-store/us/tx/melissa/h-e-b-melissa-808) also links to the store layout.

### 🏪 Finding a Store

```
User: Find HEB stores near Austin, TX

Agent uses: store_search(address="Austin, TX", radius_miles=10)
```

### 🔍 Searching Products

```
User: Search for organic milk

Agent uses: store_change(store_id="590")
Agent uses: product_search(query="organic milk")
```

### 📋 Getting Product Details

```
User: What are the ingredients in H-E-B olive oil?

Agent uses: product_search(query="heb olive oil")
Agent uses: product_get(product_id="127074")
# Returns: ingredients, nutrition facts, warnings, dietary attributes
```

The `product_get` tool returns:
- 🥗 **Ingredients** - Full ingredient statement
- 📊 **Nutrition Facts** - Complete FDA panel
- ⚠️ **Safety Warnings** - Allergen info and precautions
- 🌿 **Dietary Attributes** - Gluten-free, organic, vegan, kosher, etc.
- 📍 **Store Location** - Aisle or section

### 🛒 Adding to Cart

```
User: Add 2 gallons of milk to my cart

Agent uses: cart_add(product_id="123456", quantity=2)
# Returns preview for confirmation

Agent uses: cart_add(product_id="123456", quantity=2, confirm=true)
# ✅ Added to cart!
```

### 🎟️ Clipping Coupons

```
User: Find coupons for cereal

Agent uses: coupon_search(query="cereal")
Agent uses: coupon_clip(coupon_id="ABC123", confirm=true)
# ✅ Coupon clipped!
```

---

## 🔐 Session Management

HEB uses bot detection that expires every ~11 minutes. This MCP handles it automatically!

### ⚡ Fast Auto-Refresh (Recommended)

With `[browser]` support installed:

```
Agent uses: session_refresh()
# ✅ Completes in ~10-15 seconds
```

### 🔑 Auto-Login

Save your credentials once for automatic login:

```
Agent uses: session_save_credentials(email="you@email.com", password="...")
# Credentials stored securely in system keyring
# Future session refreshes will auto-login!
```

---

## 🧰 Available Tools

### 🏪 Store Tools
| Tool | Description |
|------|-------------|
| `store_search` | Find stores by address |
| `store_change` | Set preferred store |
| `store_get_default` | Get current default store |

### 🔍 Product Tools
| Tool | Description |
|------|-------------|
| `product_search` | Search products with pricing |
| `product_search_batch` | Search multiple products (up to 20) |
| `product_get` | Get detailed product info |
| `shopping_plan` | Rank product matches, show pickup and aisle views, and match coupons |
| `shopping_history_list` | List completed recipe shopping lists |
| `shopping_history_get` | Retrieve a saved list to reuse |
| `shopping_history_compare` | Compare ingredients across saved weeks |
| `shopping_history_save` | Save a completed trip for later |

### 🛒 Cart Tools
| Tool | Description |
|------|-------------|
| `cart_check_auth` | Check authentication status |
| `cart_get` | View cart contents |
| `cart_add` | Add item (requires confirmation) |
| `cart_add_many` | Bulk add multiple items |
| `cart_remove` | Remove item |

### 🎟️ Coupon Tools
| Tool | Description |
|------|-------------|
| `coupon_list` | List available coupons |
| `coupon_search` | Search coupons by keyword |
| `coupon_clip` | Clip a coupon |
| `coupon_clipped` | List your clipped coupons |

### 🔐 Session Tools
| Tool | Description |
|------|-------------|
| `session_status` | Check session health |
| `session_refresh` | Refresh/login session |
| `session_save_credentials` | Save credentials for auto-login |
| `session_clear` | Logout |

---

## 📚 Documentation

- 🔧 [Troubleshooting Guide](docs/TROUBLESHOOTING.md) - Solutions for common issues
- 🤝 [Contributing](CONTRIBUTING.md) - How to contribute
- 📝 [Changelog](CHANGELOG.md) - Version history
- 🔒 [Security](SECURITY.md) - Security policy

---

## 🛠️ Development

```bash
# Clone repository
git clone https://github.com/nick-pape/texas-grocery-mcp
cd texas-grocery-mcp

# Install with dev dependencies
pip install -e ".[dev]"
playwright install chromium

# Run tests
pytest tests/ -v

# Linting & type checking
ruff check src/
mypy src/
```

### 🐳 Docker

```bash
docker-compose up --build
```

---

## 🏗️ Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                    User's MCP Environment                    │
│                                                             │
│  ┌─────────────────────┐    ┌─────────────────────────────┐ │
│  │  🎭 Playwright MCP  │    │   🛒 Texas Grocery MCP      │ │
│  │  (Browser Auth)     │───▶│   (Grocery Logic)           │ │
│  └─────────────────────┘    └─────────────────────────────┘ │
│                                        │                     │
└────────────────────────────────────────┼─────────────────────┘
                                         │
                                         ▼
                                   🌐 HEB GraphQL API
```

---

## 📄 License

MIT © Michael Walker

---

<p align="center">
  Made with ❤️ in Texas 🤠
</p>
