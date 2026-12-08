"""Regression and performance tests for Layer 1 & Layer 2A optimizations."""
from pathlib import Path
from lupa.luajit21 import LuaRuntime

ROOT = Path(__file__).resolve().parents[1]


def test_hidden_books_fast_paths():
    lua = LuaRuntime(unpack_returned_tuples=True)
    lua.globals().plugin_root = ROOT.as_posix()
    lua.execute(r'''
package.path = plugin_root .. '/?.lua;' .. package.path
local persisted = {}
package.loaded['infra/sui_store'] = {
    get = function(_, k, d) local v = persisted[k]; if v == nil then return d end; return v end,
    set = function(_, k, v) persisted[k] = v end,
}
package.loaded['infra/sui_i18n'] = { translate = function(s) return s end }
local existing = {
    ['/mnt/us/books/a.epub'] = true,
    ['/mnt/us/books/b.epub'] = true,
}
package.loaded['libs/libkoreader-lfs'] = {
    attributes = function(p) return existing[p] and 'file' or nil end,
}

local Hidden = require('features/library/sui_hidden_books')
local key_calls = 0
local orig_key = Hidden.key
Hidden.key = function(p)
    key_calls = key_calls + 1
    return orig_key(p)
end

assert(not Hidden.hasAny())
local gen0 = Hidden.generation()
assert(not Hidden.isHidden('/mnt/us/books/a.epub'))
assert(key_calls == 0, 'empty hidden list must short-circuit without Hidden.key()')

local input = { '/mnt/us/books/a.epub', '/mnt/us/books/b.epub' }
local copy = Hidden.filterPaths(input)
assert(copy ~= input and #copy == 2)

assert(Hidden.hide('/mnt/us/books/a.epub'))
assert(Hidden.hasAny())
assert(Hidden.generation() > gen0)

-- Canonical fast hit and fast miss must bypass Hidden.key() regex/split work.
key_calls = 0
assert(Hidden.isHidden('/mnt/us/books/a.epub'))
assert(not Hidden.isHidden('/mnt/us/books/b.epub'))
assert(key_calls == 0, 'canonical fast path unexpectedly invoked Hidden.key()')

-- Non-canonical paths still normalize via Hidden.key().
assert(Hidden.isHidden('/mnt/base-us/books/a.epub'))
assert(Hidden.isHidden('/mnt/us/books/../books//a.epub'))
assert(Hidden.isHidden('/mnt/us/books/a.epub/'))
assert(key_calls == 3)

local gen1 = Hidden.generation()
assert(Hidden.restore('/mnt/us/books/a.epub'))
assert(not Hidden.hasAny())
assert(Hidden.generation() > gen1)

-- External table clear bumps generation cleanly.
persisted['simpleui_hidden_books'] = { ['/mnt/us/books/b.epub'] = { file = '/mnt/us/books/b.epub' } }
local gen2 = Hidden.generation()
assert(gen2 > gen1 and Hidden.hasAny())
persisted['simpleui_hidden_books'] = nil
assert(Hidden.generation() > gen2 and not Hidden.hasAny())
''')
    print('PASS test_hidden_books_fast_paths')


def test_library_scan_and_module_library_cache():
    lua = LuaRuntime(unpack_returned_tuples=True)
    lua.globals().plugin_root = ROOT.as_posix()
    lua.execute(r'''
package.path = plugin_root .. '/?.lua;' .. package.path

local files = {}
local dir_entries = { '.', '..' }
local dir_mtime = 100
for i = 1, 1000 do
    local name = string.format('book_%04d.epub', i)
    dir_entries[#dir_entries + 1] = name
    files['/books/' .. name] = { mode = 'file', modification = i, size = 1024 + i }
end

package.loaded['libs/libkoreader-lfs'] = {
    attributes = function(path, what)
        if path == '/books' then
            if what == 'modification' then return dir_mtime end
            return { mode = 'directory', modification = dir_mtime }
        end
        local info = files[path]
        if not info then return nil end
        return what and info[what] or info
    end,
    dir = function(path)
        assert(path == '/books')
        local idx = 0
        return function()
            idx = idx + 1
            return dir_entries[idx]
        end
    end,
}
package.loaded['logger'] = { dbg = function() end, warn = function() end }
package.loaded['device'] = { home_dir = '/books' }
package.loaded['features/library/sui_bim_stamp'] = { get = function() return nil end }
G_reader_settings = { readSetting = function() return '/books' end }

local saved = {}
package.loaded['infra/sui_store'] = {
    get = function(_, k) return saved[k] end,
    set = function(_, k, v) saved[k] = v end,
    readSetting = function(_, k) return saved[k] end,
    saveSetting = function(_, k, v) saved[k] = v end,
}
package.loaded['infra/sui_config'] = {
    readChoice = function(k, _, default) return saved[k] or default end,
}
package.loaded['infra/sui_i18n'] = { translate = function(s) return s end }
package.loaded['util'] = { stringLower = string.lower }
package.loaded['features/library/sui_finished_books'] = {
    isHidden = function() return false end,
    makeSubmenuItem = function() return {} end,
}
package.loaded['modules/module_books_shared'] = {}

local sort_calls = 0
local orig_sort = table.sort
table.sort = function(t, cmp)
    sort_calls = sort_calls + 1
    return orig_sort(t, cmp)
end

local LibraryScan = require('engines/sui_library_scan')
local get_raw_calls = 0
local orig_get_raw = LibraryScan.getRaw
LibraryScan.getRaw = function(...)
    get_raw_calls = get_raw_calls + 1
    return orig_get_raw(...)
end

local page_state = {}
package.loaded['engines/sui_section_label'] = {
    PageState = {
        setPage = function(ctx, id, p) page_state[ctx.pfx .. id] = p end,
        get     = function(ctx, id) return page_state[ctx.pfx .. id] or 1, 1 end,
    },
}
package.loaded['engines/sui_book_grid'] = {
    makeModule = function(spec)
        spec.build = function(_, ctx)
            ctx._row_fps_flat_library = ctx._row_fps_flat_library or spec.getFileList(ctx)
            return ctx._row_fps_flat_library
        end
        return spec
    end,
    getBookTitle = function(fp) return fp end,
}

local Hidden = require('features/library/sui_hidden_books')
local Library = require('modules/module_library')

local ctx = { pfx = 'hs_' }
local t0 = os.clock()
local first = Library.build(nil, ctx)
local cold_ms = (os.clock() - t0) * 1000
assert(#first == 1000 and first[1] == '/books/book_1000.epub')
assert(get_raw_calls == 1 and sort_calls == 1, 'cold build should scan and sort once')

-- Unchanged dir: repeated builds and ctx rebuilds must do 0 scans and 0 sorts.
local t1 = os.clock()
for _ = 1, 20 do
    local rebuilt = { pfx = 'hs_' }
    local list = Library.build(nil, rebuilt)
    assert(#list == 1000 and list[1] == '/books/book_1000.epub')
end
local warm_ms = (os.clock() - t1) * 1000 / 20
assert(get_raw_calls == 1 and sort_calls == 1,
    string.format('warm rebuilds did extra work: getRaw=%d sort=%d', get_raw_calls, sort_calls))
print(string.format('  benchmark (1000 books): cold=%.2fms warm_rebuild=%.3fms', cold_ms, warm_ms))

-- Arrival on kept-alive ctx resets date_desc back to page 1 in a single pass.
page_state['hs_flat_library'] = 4
dir_mtime = 200
dir_entries[#dir_entries + 1] = 'new_arrival.epub'
files['/books/new_arrival.epub'] = { mode = 'file', modification = 5000, size = 2048 }
local updated = Library.build(nil, ctx)
assert(#updated == 1001 and updated[1] == '/books/new_arrival.epub')
assert(page_state['hs_flat_library'] == 1)
assert(get_raw_calls == 3 and sort_calls == 2)

-- Hide and restore invalidate sorted cache without resetting page.
page_state['hs_flat_library'] = 3
assert(Hidden.hide('/books/new_arrival.epub'))
local after_hide = Library.getFileList({ pfx = 'hs_' })
assert(#after_hide == 1000 and after_hide[1] == '/books/book_1000.epub')
assert(page_state['hs_flat_library'] == 3)
assert(Hidden.restore('/books/new_arrival.epub'))
local after_restore = Library.getFileList({ pfx = 'hs_' })
assert(#after_restore == 1001 and after_restore[1] == '/books/new_arrival.epub')
assert(page_state['hs_flat_library'] == 3)

table.sort = orig_sort
''')
    print('PASS test_library_scan_and_module_library_cache')


def test_cover_cache_fast_paths():
    lua = LuaRuntime(unpack_returned_tuples=True)
    lua.globals().plugin_root = ROOT.as_posix()
    lua.execute(r'''
package.path = plugin_root .. '/?.lua;' .. package.path

local function makeBB(w, h)
    return {
        _w = w, _h = h, stride = w, _freed = false,
        getWidth = function(self) return self._w end,
        getHeight = function(self) return self._h end,
        getType = function() return 1 end,
        getBpp = function() return 8 end,
        blitFrom = function() end,
        free = function(self) self._freed = true end,
    }
end

local lfs_calls, bim_calls = 0, 0
package.loaded['ffi/blitbuffer'] = {
    new = function(w, h) return makeBB(w, h) end,
}
package.loaded['ui/renderimage'] = {
    scaleBlitBuffer = function(_, src, w, h) return makeBB(w, h) end,
}
package.loaded['datastorage'] = { getDataDir = function() return '/tmp' end }
package.loaded['device'] = { screen = { getWidth = function() return 1072 end, getHeight = function() return 1448 end } }
package.loaded['ui/uimanager'] = { scheduleIn = function() end, unschedule = function() end }
package.loaded['logger'] = { dbg = function() end, info = function() end, warn = function() end }
package.loaded['infra/sui_i18n'] = { translate = function(s) return s end }
package.loaded['infra/sui_store'] = {
    get = function() return nil end, set = function() end,
    readSetting = function() return nil end, saveSetting = function() end,
    isTrue = function() return false end, nilOrTrue = function() return true end,
    memoize = function(f) return f end,
}
package.loaded['infra/sui_backdrop'] = {}
package.loaded['infra/sui_fonts'] = {}
package.loaded['infra/sui_text'] = {}
package.loaded['infra/sui_paths'] = { getPluginDir = function() return plugin_root .. '/' end }
package.loaded['util'] = {}
package.loaded['ffi/util'] = { template = function(s) return s end }
package.loaded['libs/libkoreader-lfs'] = {
    attributes = function(path, what)
        if path:find('/resources/icons/mdlight', 1, true) then return nil end
        lfs_calls = lfs_calls + 1
        return what == 'mode' and 'file' or { mode = 'file' }
    end,
}

local raw_cover = makeBB(400, 600)
local bim = {
    getBookInfo = function(_, fp, decode)
        bim_calls = bim_calls + 1
        return { cover_fetched = true, has_cover = true, ignore_cover = false, cover_bb = decode and raw_cover or nil }
    end,
    isCachedCoverInvalid = function() return false end,
    deleteBookInfo = function() end,
    setBookInfoProperties = function() end,
    extractBookInfo = function() end,
}
package.loaded['bookinfomanager'] = bim
G_reader_settings = { readSetting = function() end }

local Config = require('infra/sui_config')
local fp = '/books/cover_test.epub'

lfs_calls, bim_calls = 0, 0
local bb1 = Config.getStretchedCoverBB(fp, 120, 180)
assert(bb1 and bb1:getWidth() == 120 and bb1:getHeight() == 180)
assert(lfs_calls == 1 and bim_calls == 2)

-- Warm hit (exact or smaller) must make 0 lfs.attributes and 0 bim:getBookInfo calls.
lfs_calls, bim_calls = 0, 0
local bb2 = Config.getStretchedCoverBB(fp, 120, 180)
local bb3 = Config.getStretchedCoverBB(fp, 90, 135)
assert(bb2 == bb1 and bb3 == bb1)
assert(lfs_calls == 0 and bim_calls == 0,
    string.format('warm stretched cache hit touched disk/sqlite: lfs=%d bim=%d', lfs_calls, bim_calls))

-- Larger request must fall through and upgrade cached bitmap.
local bb4 = Config.getStretchedCoverBB(fp, 200, 300)
assert(bb4 and bb4:getWidth() == 200 and bb4:getHeight() == 300 and lfs_calls > 0 and bim_calls > 0)

-- Pending extraction flag bypasses fast path; dropCoverCaches invalidates.
Config._cover_extract_pending[fp] = true
lfs_calls, bim_calls = 0, 0
Config.getStretchedCoverBB(fp, 120, 180)
assert(lfs_calls > 0 and bim_calls > 0)
Config.dropCoverCaches(fp)
lfs_calls, bim_calls = 0, 0
Config.getStretchedCoverBB(fp, 120, 180)
assert(lfs_calls > 0 and bim_calls > 0)

-- Cropped cover fast path: warm hit makes 0 lfs and 0 bim calls.
lfs_calls, bim_calls = 0, 0
local c1 = Config.getCroppedCoverBB(fp, 80, 80, 'left')
assert(c1 and c1:getWidth() == 80 and c1:getHeight() == 80 and lfs_calls > 0 and bim_calls > 0)
lfs_calls, bim_calls = 0, 0
local c2 = Config.getCroppedCoverBB(fp, 80, 80, 'left')
assert(c2 == c1 and lfs_calls == 0 and bim_calls == 0,
    string.format('warm cropped cache hit touched disk/sqlite: lfs=%d bim=%d', lfs_calls, bim_calls))
''')
    print('PASS test_cover_cache_fast_paths')


def test_ring_mask_quantization():
    lua = LuaRuntime(unpack_returned_tuples=True)
    lua.globals().plugin_root = ROOT.as_posix()
    lua.execute(r'''
package.path = plugin_root .. '/?.lua;' .. package.path

local function makeBB(w, h)
    local buf = {}
    return {
        _w = w, _h = h,
        getWidth = function() return w end,
        getHeight = function() return h end,
        fill = function() end,
        invertRect = function() end,
        getPixel = function(_, px, py)
            local v = buf[py * w + px] or 255
            return { getColor8 = function() return { a = v } end }
        end,
        setPixel = function(_, px, py, c) buf[py * w + px] = c end,
    }
end
package.loaded['ffi/blitbuffer'] = {
    TYPE_BB8 = 1,
    COLOR_WHITE = 255,
    Color8 = function(v) return v end,
    new = makeBB,
}
local builds = {}
package.loaded['infra/sui_raster_cache'] = {
    get = function(kind, key, build, ...)
        builds[key] = (builds[key] or 0) + 1
        return build(...)
    end,
}

local AA = require('infra/sui_aa_paint')
-- Minimal stub cache to assert distinctness without rebuilding every pixel twice.
local seen_keys = {}
package.loaded['infra/sui_raster_cache'].get = function(kind, key, build, ...)
    if not seen_keys[key] then
        seen_keys[key] = build(...)
        builds[key] = 1
    else
        builds[key] = builds[key] + 1
    end
    return seen_keys[key]
end

local r1 = AA.ringMask(20, 3, 0.371)
local r2 = AA.ringMask(20, 3, 0.372)
assert(r1 == r2, 'nearby fractions must share quantized ringMask entry')
local key_37 = string.format('%.17g:%.17g:%.4f:%.17g', 20, 3, 0.37, 0.32)
assert(builds[key_37] == 2)

AA.ringMask(20, 3, 0)
AA.ringMask(20, 3, 0.001)
AA.ringMask(20, 3, 0.999)
AA.ringMask(20, 3, 1)
assert(seen_keys[string.format('%.17g:%.17g:%.4f:%.17g', 20, 3, 0, 0.32)] ~= nil)
assert(seen_keys[string.format('%.17g:%.17g:%.4f:%.17g', 20, 3, 0.005, 0.32)] ~= nil)
assert(seen_keys[string.format('%.17g:%.17g:%.4f:%.17g', 20, 3, 0.995, 0.32)] ~= nil)
assert(seen_keys[string.format('%.17g:%.17g:%.4f:%.17g', 20, 3, 1, 0.32)] ~= nil)
''')
    print('PASS test_ring_mask_quantization')


def test_memory_incremental_gc():
    lua = LuaRuntime(unpack_returned_tuples=True)
    lua.globals().plugin_root = ROOT.as_posix()
    lua.execute(r'''
package.path = plugin_root .. '/?.lua;' .. package.path

local scheduled = {}
local unscheduled = 0
package.loaded['logger'] = { warn = function() end }
package.loaded['device'] = { screen = { getWidth = function() return 1072 end, getHeight = function() return 1448 end } }
package.loaded['ui/uimanager'] = {
    scheduleIn = function(_, delay, fn) scheduled[#scheduled + 1] = { delay = delay, fn = fn } end,
    unschedule = function(_, fn)
        for i = #scheduled, 1, -1 do
            if scheduled[i].fn == fn then
                table.remove(scheduled, i)
                unscheduled = unscheduled + 1
            end
        end
    end,
}

local gc_calls = {}
local step_results = { false, false, true }
local step_idx = 0
local orig_cg = collectgarbage
collectgarbage = function(opt, arg)
    gc_calls[#gc_calls + 1] = { opt = opt, arg = arg }
    if opt == 'step' then
        step_idx = step_idx + 1
        return step_results[step_idx] == true
    end
    return 0
end

local Memory = require('infra/sui_memory')
Memory.noteReleased(10 * 1024 * 1024)
assert(#scheduled == 1 and scheduled[1].delay == 1.5)

-- Drive incremental steps: 2 false steps -> rescheduled at 0.05s, 3rd true -> done.
scheduled[1].fn()
assert(#scheduled == 2 and scheduled[2].delay == 0.05)
scheduled[2].fn()
assert(#scheduled == 3 and scheduled[3].delay == 0.05)
scheduled[3].fn()
assert(#scheduled == 3, 'incremental GC must stop rescheduling once step returns true')
assert(#gc_calls == 3 and gc_calls[1].opt == 'step' and gc_calls[1].arg == 200)

-- Memory.reset() cancels pending incremental step cleanly.
step_results = { false, false, false }
step_idx = 0
Memory.noteReleased(10 * 1024 * 1024)
assert(#scheduled == 1)
local initial = scheduled[1]
initial.fn()
assert(#scheduled == 2)
Memory.reset()
assert(#scheduled == 0, 'Memory.reset must cancel all pending GC timers')

collectgarbage = orig_cg
''')
    print('PASS test_memory_incremental_gc')


def test_coalesced_dirty_and_adjacent_prefetch():
    lua = LuaRuntime(unpack_returned_tuples=True)
    lua.globals().plugin_root = ROOT.as_posix()
    lua.execute(r'''
package.path = plugin_root .. '/?.lua;' .. package.path

local function GeomNew(_, o)
    return { x = o.x, y = o.y, w = o.w or 0, h = o.h or 0 }
end
package.loaded['ui/geometry'] = { new = GeomNew }
package.loaded['ui/bidi'] = {}
package.loaded['device'] = { screen = { getWidth = function() return 1072 end, getHeight = function() return 1448 end } }
package.loaded['logger'] = { dbg = function() end, info = function() end, warn = function() end }
package.loaded['infra/sui_i18n'] = { translate = function(s) return s end }
package.loaded['ffi/util'] = { template = function(s) return s end }
package.loaded['util'] = {}
package.loaded['libs/libkoreader-lfs'] = { attributes = function() return nil end }

local scheduled = {}
local dirty_calls = {}
local fake_ui_mgr = {
    FULL_REFRESH_COUNT = 6,
    scheduleIn = function(_, d, fn) scheduled[#scheduled + 1] = { delay = d, fn = fn, active = true } end,
    unschedule = function(_, fn)
        for _, item in ipairs(scheduled) do
            if item.fn == fn then item.active = false end
        end
    end,
    setDirty = function(_, target, fn)
        if type(fn) == 'function' then
            local rtype, rect, fast = fn()
            dirty_calls[#dirty_calls + 1] = { rtype = rtype, rect = rect, fast = fast }
        else
            dirty_calls[#dirty_calls + 1] = { rtype = fn }
        end
    end,
}
package.loaded['ui/uimanager'] = fake_ui_mgr

local cached_covers = {}
local missing_covers = { ['/books/p07.epub'] = true }
local fetched_covers = {}
package.loaded['infra/sui_cover_cache'] = {
    get = function(_, fp) return cached_covers[fp] end,
}

local fake_config = {
    _cover_extract_queue = {},
    cover_extraction_pending = false,
    isCoverMissing = function(fp) return missing_covers[fp] == true end,
    getStretchedCoverBB = function(fp, w, h)
        fetched_covers[#fetched_covers + 1] = { fp = fp, w = w, h = h }
        cached_covers[fp] = { getWidth = function() return w end, getHeight = function() return h end }
        return cached_covers[fp]
    end,
    flushCoverQueue = function() end,
}
package.loaded['infra/sui_config'] = fake_config
package.loaded['infra/sui_core'] = {
    isUncovered = function() return true end,
    getInnerW = function() return 900 end,
}
package.loaded['features/sui_style'] = {
    SHADOW_MODULES = 'modules',
    coverShadowOffset = function() return 6 end,
}
package.loaded['infra/sui_store'] = {
    get = function() return nil end, set = function() end,
    readSetting = function() return nil end, saveSetting = function() end,
    isTrue = function() return false end, nilOrTrue = function() return true end,
    memoize = function(f) return f end,
}

local function stub_mod() return {} end
for _, name in ipairs({
    'ui/widget/container/bottomcontainer', 'ui/widget/button',
    'ui/widget/container/centercontainer', 'ui/widget/overlapgroup',
    'ui/font', 'ui/widget/container/framecontainer', 'ui/gesturerange',
    'ui/widget/horizontalspan', 'ui/widget/container/inputcontainer',
    'ui/widget/container/leftcontainer', 'ui/widget/textwidget',
    'ui/widget/titlebar', 'ui/widget/horizontalgroup',
    'ui/widget/verticalgroup', 'ui/widget/verticalspan',
    'infra/sui_bento', 'infra/sui_memory', 'infra/sui_perf',
    'modules/moduleregistry', 'ui/event', 'screens/sui_bottombar',
    'engines/sui_section_label', 'infra/sui_virtual_paths',
    'features/sui_wallpaper', 'infra/sui_backdrop',
    'features/sui_label_style', 'engines/sui_page_nav',
    'features/sui_module_chrome', 'features/library/sui_cover_widgets',
    'features/sui_cover_elements', 'infra/sui_text', 'ffi/blitbuffer',
}) do
    package.loaded[name] = stub_mod()
end
package.loaded['ui/widget/container/widgetcontainer'] = {
    new = function(self, o)
        o = o or {}
        setmetatable(o, { __index = self })
        return o
    end,
}
package.loaded['modules/module_books_shared'] = {
    getBookCover = function(fp, w, h)
        if fp == '/books/p02.epub' then return { fp = fp, w = w, h = h } end
        return nil
    end,
}

-- 1. GridRenderer.collectAdjacentPrefetchTargets & updateCovers single-cell dirty rect.
local GridRenderer = require('engines/sui_book_grid')
local fps = {}
for i = 1, 9 do fps[i] = string.format('/books/p%02d.epub', i) end
local targets = GridRenderer.collectAdjacentPrefetchTargets{
    fps = fps, page = 2, npages = 3, max_items = 3, cw = 120, ch = 180,
}
-- Page 2 -> next page 3 (p07..p09) first, then previous page 1 (p01..p03).
assert(#targets == 6)
assert(targets[1].fp == '/books/p07.epub' and targets[4].fp == '/books/p01.epub')
assert(targets[1].w == 112 and targets[1].h == 172)

local mock_grid = {
    _cover_slots = {
        { container = {}, idx = 1, fp = '/books/p01.epub', w = 120, h = 180, done = true,
          dirty_widget = { dimen = { x = 10, y = 200, w = 120, h = 210 } } },
        { container = {}, idx = 1, fp = '/books/p02.epub', w = 120, h = 180, done = false,
          dirty_widget = { dimen = { x = 150, y = 200, w = 120, h = 210 } } },
        { container = {}, idx = 1, fp = '/books/p03.epub', w = 120, h = 180, done = false,
          dirty_widget = { dimen = { x = 290, y = 200, w = 120, h = 210 } } },
    },
}
local all_done, changed, dirty_dimen = GridRenderer.updateCovers(mock_grid)
assert(changed and not all_done)
assert(dirty_dimen and dirty_dimen.x == 150 and dirty_dimen.y == 200 and dirty_dimen.w == 120 and dirty_dimen.h == 210)
''')

    # Also test ScreenWidget's coalesced _refreshBookModSlot + _scheduleCoverPrefetch
    # directly from engines/sui_screen_engine.lua.
    engine_src = (ROOT / 'engines/sui_screen_engine.lua').read_text(encoding='utf-8')
    rect_helpers = engine_src[engine_src.index('local function _hasRect('):engine_src.index('-- Lazy-loaded module references')]
    sync_and_slot = engine_src[engine_src.index('function ScreenWidget:_syncBookModLabel('):engine_src.index('-- Immediate full rebuild')]
    prefetch_fns = engine_src[engine_src.index('function ScreenWidget:_cancelCoverPrefetch('):engine_src.index('function ScreenWidget:_pauseBackgroundWork(')]

    lua.globals().engine_slice = (
        "local Geom = package.loaded['ui/geometry']\n"
        "local UIManager = package.loaded['ui/uimanager']\n"
        "local Config = package.loaded['infra/sui_config']\n"
        "local UI = package.loaded['infra/sui_core']\n"
        + rect_helpers
        + "\nlocal ScreenWidget = {}\n"
        + "local _active_screen\n"
        + "local function _sget(_, k) if k == '_instance' then return _active_screen end end\n"
        + "function ScreenWidget:isActive() return true end\n"
        + "function ScreenWidget:_bookModRefreshType() return 'ui' end\n"
        + "function ScreenWidget:_repaintIfShown(fn) UIManager:setDirty(self, fn) end\n"
        + "function ScreenWidget:_labelFor(mod) return mod._next_label end\n"
        + "function ScreenWidget:_buildModWidget(mod)\n"
        + "    return mod._next_widget, mod._next_content\n"
        + "end\n"
        + "function ScreenWidget:_makeModWrapper(_, w) return { dimen = w.dimen } end\n"
        + sync_and_slot + "\n" + prefetch_fns + "\n"
        + "return function(s) _active_screen = s; return ScreenWidget end\n"
    )
    lua.execute(r'''
local bind = assert(loadstring(engine_slice))()
local dirty_calls = package.loaded['ui/uimanager'].setDirty
local dirty_rects = {}
package.loaded['ui/uimanager'].setDirty = function(_, _, fn)
    local rtype, rect, fast = fn()
    dirty_rects[#dirty_rects + 1] = { rtype = rtype, rect = rect, fast = fast }
end

local sched = {}
package.loaded['ui/uimanager'].scheduleIn = function(_, d, fn)
    sched[#sched + 1] = { delay = d, fn = fn, active = true }
end
package.loaded['ui/uimanager'].unschedule = function(_, fn)
    for _, item in ipairs(sched) do
        if item.fn == fn then item.active = false end
    end
end

local label_parent = { { dimen = { x = 40, y = 160, w = 800, h = 28 } } }
local body_parent  = { { dimen = { x = 40, y = 196, w = 800, h = 220 } } }
local fps = {}
for i = 1, 9 do fps[i] = string.format('/books/p%02d.epub', i) end
local next_label = { dimen = { w = 800, h = 28 } }
local next_widget = {
    dimen = { x = 40, y = 196, w = 800, h = 220 },
    _prefetch_info = { fps = fps, page = 2, npages = 3, max_items = 3, cw = 120, ch = 180 },
}
local mod = {
    id = 'flat_library',
    build = function() end,
    _next_label = next_label,
    _next_widget = next_widget,
    _next_content = next_widget,
}

local screen = {
    _id = 'hs',
    _ctx_cache = {},
    _book_mod_label_slots = {
        flat_library = { parent = label_parent, index = 1, mod = mod, col_w = 800 },
    },
    _book_mod_slots = {
        flat_library = { parent = body_parent, index = 1, mod = mod, col_w = 800, has_menu = false },
    },
}
local ScreenWidget = bind(screen)
setmetatable(screen, { __index = ScreenWidget })

assert(screen:_refreshBookModSlot('flat_library'))
-- Label (y=160..188) and grid (y=196..416) must coalesce into ONE dirty rect!
assert(#dirty_rects == 1, 'expected 1 coalesced dirty rect, got ' .. #dirty_rects)
local r = dirty_rects[1].rect
assert(r.x == 40 and r.y == 160 and r.w == 800 and r.h == 256)

-- Prefetch timer scheduled at 0.35s idle delay; drives 1 uncached decode per 0.05s tick.
assert(#sched == 1 and sched[1].delay == 0.35)
local active_ticks = 0
while #sched > 0 do
    local item = table.remove(sched, 1)
    if item.active then
        active_ticks = active_ticks + 1
        item.fn()
    end
end
-- 6 adjacent targets, 1 is marked missing (/books/p07.epub), so 5 ticks total.
assert(active_ticks == 5, 'expected 5 prefetch ticks, got ' .. active_ticks)
local cover_cache = package.loaded['infra/sui_cover_cache']
for _, fp in ipairs({'/books/p08.epub','/books/p09.epub','/books/p01.epub','/books/p02.epub','/books/p03.epub'}) do
    assert(cover_cache:get(fp) ~= nil, 'missing prefetched cover: ' .. fp)
end
assert(cover_cache:get('/books/p07.epub') == nil)

package.loaded['ui/uimanager'].setDirty = dirty_calls
''')
    print('PASS test_coalesced_dirty_and_adjacent_prefetch')


if __name__ == '__main__':
    test_hidden_books_fast_paths()
    test_library_scan_and_module_library_cache()
    test_cover_cache_fast_paths()
    test_ring_mask_quantization()
    test_memory_incremental_gc()
    test_coalesced_dirty_and_adjacent_prefetch()
    print('All performance and optimization regression tests passed.')
