/**
 * browse.js
 * Frontend logic for the visual file browser.
 * Handles directory fetching, grid rendering, lazy loading, navigation, and pagination.
 */

// Global variable to store current folder path for XML update
// Update XML – field config and current path now in clu-update-xml.js

document.addEventListener('DOMContentLoaded', () => {
    // Restore saved items-per-page preference before the first directory load
    restoreItemsPerPage();
    const perPageSelect = document.getElementById('itemsPerPage');
    if (perPageSelect) perPageSelect.addEventListener('change', () => changeItemsPerPage(perPageSelect.value));
    restoreCardSize();
    initPaginationStickyObserver();

    // Initialize with path from URL: prefer clean URL path, fallback to query param
    const initialPath = window.INITIAL_PATH ||
        new URLSearchParams(window.location.search).get('path') ||
        '';
    // Restore letter/search/page/view (and scroll, when the browser kept this
    // entry's state) so coming back to /collection lands where the user left.
    restoreNavState(initialPath, { ...readNavStateFromUrl(), ...(history.state || {}) });

    // Load dashboard data if at root or library root level
    // Check if path is empty, '/', or a library root (e.g., '/data', '/manga')
    const isLibraryRoot = !initialPath || initialPath === '/' ||
        (initialPath.startsWith('/') && initialPath.split('/').filter(Boolean).length <= 1);
    if (isLibraryRoot) {
        loadFavoritePublishers();
        loadWantToRead();
        loadContinueReadingSwiper();
        loadOnTheStackSwiper();
        loadNewReleasesSwiper();
        loadRecentlyAddedSwiper();
    }

    // Fetch read issues for status icons (cached client-side for performance)
    loadReadIssues();

    // Let the shared reader update this page's badges when it marks an issue
    // read -- the third leg of reader.js's host contract (_readerAllItems,
    // _readerReadIssuesSet, _readerOnMarkedRead). Without it, finishing a comic
    // in the reader left the on-screen icon unfilled until the grid re-rendered.
    window._readerOnMarkedRead = function (path) {
        readIssuesSet.add(path);
        updateReadIcon(path, true);
    };
});

/**
 * Load the set of read issue paths and reconcile the grid with it.
 *
 * Matching is exact, byte-for-byte, against issues_read.issue_path -- those
 * paths are stored byte-exact so they join against file_index.path, so nothing
 * here may trim, case-fold or normalise a path.
 */
function loadReadIssues() {
    return fetch('/api/issues-read-paths')
        .then(r => r.json())
        .then(data => {
            readIssuesSet = new Set(data.paths || []);
            // Republish: this REBINDS the variable, so a reference handed to
            // reader.js earlier is an orphan and the reader would mark issues
            // read into a Set nobody reads. Same hazard and same fix as
            // reading_list.loadReadIssues.
            window._readerReadIssuesSet = readIssuesSet;
            // Back-fill. This request races loadDirectory(): whichever wins, the
            // icons end up right -- renderPage reads the Set when it wins, this
            // sweep fixes the grid when it loses. Deliberately NOT a renderPage()
            // call, which would drop and re-request every thumbnail on the page.
            applyReadIconsToGrid();
        })
        .catch(err => console.warn('Failed to load read issues:', err));
}

// State
let currentPath = '';
// True while the loaded folder is a library root (/api/browse reports no
// parent there). A root is not necessarily '/data' -- any library path works.
let currentIsLibraryRoot = true;
let isLoading = false;
let allItems = []; // Stores all files and folders for the current directory
// Comic pinned as the current folder's cover, or null. Comes from /api/browse
// so the three-dots item can read "Set" vs "Unset" without a request per file.
let pinnedCover = null;
let readIssuesSet = new Set(); // Cached set of read issue paths for O(1) lookups
let currentPage = 1;
// The server's default (helpers/paging.py), read off #itemsPerPage's
// data-default-per-page; restoreItemsPerPage() may replace it.
let itemsPerPage = CLU.defaultPerPage(document.getElementById('itemsPerPage'));

// Multi-file selection state
const selectedFiles = new Set();
let lastClickedFileItem = null;
let lastClickedFilePath = null;

// All Books mode state
let isAllBooksMode = false;
let allBooksData = null;
let folderViewPath = '';
let backgroundLoadingActive = false; // Track if background loading is happening
let allBooksTotal = 0;          // Total filtered count returned by the server
// All Books' total before the search box or a letter narrowed it, as the
// server sent it with this page (all_total): the count reads "Showing 3 of
// 1,204 files" rather than "3 files". Not remembered across loads, so files
// indexed since the page opened are counted.
let allBooksUnnarrowed = null;
let allBooksLetters = [];       // Available letter buckets returned by the server
let allBooksAbort = null;       // AbortController for the current paged fetch

// Recently Added mode state
let isRecentlyAddedMode = false;

// Continue Reading mode state
let isContinueReadingMode = false;

// On the Stack mode state
let isOnTheStackMode = false;

// Missing XML mode state
let isMissingXmlMode = false;

// Filter state
let currentFilter = 'all';
let gridSearchTerm = '';  // Normalized (trimmed, lowercase) for filtering
let gridSearchRaw = '';   // Original input value for display

// AbortController for in-flight metadata/thumbnail batch requests
let batchAbortController = null;

// =============================================================================
// Navigation state in the URL
// =============================================================================
// The folder, view (All Books / Missing XML), letter filter, search text and
// page live in the query string, so Back/Forward, reload and bookmarks all
// return to the same listing. A folder or view change pushes a history entry;
// filter/search/page changes replace the current one, so Back goes to the
// previous folder rather than replaying every keystroke.

const NAV_VIEWS = ['all', 'missing-xml'];
let navRestoring = false;    // true while restoreNavState drives the loaders
let restoreRunning = false;  // one restore loop at a time...
let pendingRestore = null;   // ...applying only the newest request
let navSearchSyncTimer = null;
let navScrollSaveTimer = null;

if ('scrollRestoration' in history) {
    // The grid renders asynchronously, so the browser's own restore fires
    // against an empty page. restoreNavState scrolls once the grid is in.
    history.scrollRestoration = 'manual';
}

/** The /collection URL as the server spells it, subpath prefix included. */
function collectionBaseUrl() {
    return (window.COLLECTION_URL || '/collection').replace(/\/+$/, '');
}

/** Parse the navigation query params, ignoring anything malformed. */
function readNavStateFromUrl() {
    const p = new URLSearchParams(window.location.search);
    const view = p.get('view') || '';
    const letter = (p.get('letter') || '').toUpperCase();
    const page = parseInt(p.get('page'), 10);
    return {
        view: NAV_VIEWS.includes(view) ? view : '',
        letter: (letter === '#' || /^[A-Z]$/.test(letter)) ? letter : 'all',
        q: p.get('q') || '',
        page: page > 0 ? page : 1,
    };
}

/**
 * The folder the current URL names: ?path= when present, otherwise the
 * /collection/<relative> form under the default library (the same rule as the
 * server's collection route).
 */
function readNavPathFromUrl() {
    const queryPath = (new URLSearchParams(window.location.search).get('path') || '').trim();
    if (queryPath) return queryPath;
    const base = collectionBaseUrl();
    const pathname = window.location.pathname;
    if (!pathname.startsWith(base + '/')) return '';
    const rel = pathname.substring(base.length + 1).split('/')
        .map(seg => { try { return decodeURIComponent(seg); } catch (e) { return seg; } })
        .join('/');
    if (!rel) return '';
    const defaultRoot = (window.DEFAULT_LIBRARY_ROOT || '').replace(/\/+$/, '');
    return `${defaultRoot}/${rel}`;
}

function currentNavView() {
    if (isAllBooksMode) return 'all';
    if (isMissingXmlMode) return 'missing-xml';
    return '';
}

/**
 * Views the URL does not record (Recently Added, Continue Reading, On the
 * Stack). Their letter/search/page/scroll belong to the view, so writing them
 * would stamp them onto the folder entry underneath.
 */
function inUnsyncedView() {
    return isRecentlyAddedMode || isContinueReadingMode || isOnTheStackMode;
}

/**
 * Build the /collection URL for a path plus the current view/filter/search/page.
 * Paths inside the default library use the clean /collection/<relative> form;
 * the default root itself and other libraries use ?path= -- concatenating an
 * absolute path onto /collection/ would produce a double slash, which
 * Werkzeug's merge_slashes 308-redirects on refresh and mangles the path.
 * Each segment is encoded: a raw '#', '?' or '%' in a folder name would
 * otherwise end the path early or be misread on reload.
 */
function buildCollectionUrl(path) {
    const defaultRoot = (window.DEFAULT_LIBRARY_ROOT || '').replace(/\/+$/, '');
    const collectionUrl = collectionBaseUrl();
    let base = collectionUrl;
    const params = new URLSearchParams();
    if (path && defaultRoot && path.startsWith(defaultRoot + '/')) {
        base = collectionUrl + '/' + path.substring(defaultRoot.length + 1)
            .split('/').map(encodeURIComponent).join('/');
    } else if (path) {
        params.set('path', path);
    }
    const view = currentNavView();
    if (view) params.set('view', view);
    if (currentFilter && currentFilter !== 'all') params.set('letter', currentFilter);
    if (gridSearchRaw.trim()) params.set('q', gridSearchRaw);
    if (currentPage > 1) params.set('page', String(currentPage));
    const qs = params.toString();
    return qs ? `${base}?${qs}` : base;
}

/**
 * Write the current navigation state to the URL. Pushes a new entry when the
 * folder or view changed since the current entry, otherwise replaces it.
 */
function syncNavUrl() {
    clearTimeout(navSearchSyncTimer);
    if (navRestoring) return;
    if (inUnsyncedView()) return;
    const state = {
        path: currentPath,
        view: currentNavView(),
        letter: currentFilter,
        q: gridSearchRaw,
        page: currentPage,
    };
    const url = buildCollectionUrl(currentPath);
    const prev = history.state;
    const isNewEntry = !prev || prev.path !== state.path || (prev.view || '') !== state.view;
    try {
        if (isNewEntry) {
            history.pushState(state, '', url);
        } else {
            history.replaceState({ ...prev, ...state }, '', url);
        }
    } catch (e) {
        // Safari throttles history calls; losing one update is harmless.
    }
}

/**
 * syncNavUrl after typing settles. A replaceState per keystroke trips
 * Safari's history throttle, and the swallowed failure leaves a stale q.
 */
function syncNavUrlSoon() {
    clearTimeout(navSearchSyncTimer);
    navSearchSyncTimer = setTimeout(syncNavUrl, 300);
}

/**
 * Store the scroll position on the current history entry. Called before a
 * folder/view load tears the grid down, when leaving the page (reader,
 * series page...), and shortly after each scroll, so Back returns to the
 * same spot.
 */
function rememberScroll() {
    clearTimeout(navScrollSaveTimer);
    if (navRestoring || isLoading || inUnsyncedView() || !history.state) return;
    try {
        history.replaceState({ ...history.state, scrollY: window.scrollY }, '');
    } catch (e) { /* ignore */ }
}
window.addEventListener('pagehide', rememberScroll);
// popstate fires after the browser has already switched entries, so the
// outgoing entry's position cannot be saved then; keep it current instead,
// or Forward always lands at the top. Debounced to the end of a scroll.
window.addEventListener('scroll', () => {
    if (navRestoring || isLoading) return;
    clearTimeout(navScrollSaveTimer);
    navScrollSaveTimer = setTimeout(rememberScroll, 200);
}, { passive: true });

/**
 * Load `path` and re-apply a saved navigation state (from the URL on first
 * load, or from history.state on Back/Forward) without writing new history.
 *
 * Requests are serialized: while one restore runs, a newer request replaces
 * any pending one and the running loop applies it next, so rapid Back presses
 * neither overlap nor replay stale entries, and navRestoring stays set for
 * the whole run.
 */
async function restoreNavState(path, nav) {
    pendingRestore = { path, nav: nav || {} };
    if (restoreRunning) return;
    restoreRunning = true;
    navRestoring = true;
    try {
        while (pendingRestore) {
            // The loaders ignore calls while another load runs; let it finish.
            while (isLoading) await new Promise(resolve => setTimeout(resolve, 50));
            const next = pendingRestore;
            pendingRestore = null;
            await applyNavState(next.path, next.nav);
        }
    } finally {
        navRestoring = false;
        restoreRunning = false;
    }
}

async function applyNavState(path, nav) {
    currentFilter = nav.letter || 'all';
    gridSearchRaw = nav.q || '';
    gridSearchTerm = gridSearchRaw.trim().toLowerCase();
    currentPage = nav.page > 0 ? nav.page : 1;

    if (nav.view === 'all' || nav.view === 'missing-xml') {
        // Go straight to the view. Loading the folder first fetched and
        // rendered its whole listing, thumbnails and metadata included, only
        // for the view to throw it away.
        enterFolderForView(path);
        if (nav.view === 'all') await loadAllBooks(true);
        else await loadMissingXml(true);
    } else {
        await loadDirectory(path, true);
    }

    // Normalise the URL (clamped page, dropped junk params) and make sure the
    // entry carries a state object so later pushes can compare against it.
    try {
        history.replaceState({
            path: currentPath, view: currentNavView(), letter: currentFilter,
            q: gridSearchRaw, page: currentPage, scrollY: nav.scrollY || 0,
        }, '', buildCollectionUrl(currentPath));
    } catch (e) { /* ignore */ }

    if (nav.scrollY) {
        requestAnimationFrame(() => window.scrollTo(0, nav.scrollY));
    }
}

/**
 * Point the page at `path` without fetching its listing, for a restore that
 * lands on All Books or Missing XML: those loaders fetch their own items.
 * The folder's header image and overlay arrive with the listing, so they are
 * cleared rather than left showing the previous folder's.
 */
function enterFolderForView(path) {
    backgroundLoadingActive = false;
    hideLoadingMoreIndicator();
    if (batchAbortController) {
        batchAbortController.abort();
        batchAbortController = null;
    }
    currentPath = path;
    clearFileSelection();
    isAllBooksMode = false;
    isRecentlyAddedMode = false;
    isContinueReadingMode = false;
    isOnTheStackMode = false;
    isMissingXmlMode = false;
    allBooksData = null;
    renderBreadcrumbs(path);
    showDashboardForPath(path);
    applyFolderArt(null, null);
}

/**
 * Handle search input changes (wired by CLU.bindSearch in updateFilterBar,
 * which waits for a pause in typing in All Books, where the server answers).
 * @param {string} value - The search term
 */
function onGridSearch(value) {
    gridSearchRaw = value;  // Keep original for display
    gridSearchTerm = value.trim().toLowerCase();  // Normalize for filtering
    currentPage = 1; // Reset to first page when searching

    if (isAllBooksMode) {
        fetchAllBooksPage();
        return;
    }
    renderPage();
    loadVisiblePageData();
    syncNavUrlSoon();
}

/**
 * Get filtered items based on current filter and search term.
 * @returns {Array} Filtered items
 */
function getFilteredItems() {
    let filtered = allItems;

    // Apply search filter first
    if (gridSearchTerm) {
        filtered = filtered.filter(item =>
            item.name.toLowerCase().includes(gridSearchTerm)
        );
    }

    // Then apply letter filter
    if (currentFilter !== 'all') {
        filtered = filtered.filter(item => {
            if (currentFilter === '#') {
                return !/^[A-Za-z]/.test(item.name.charAt(0));
            }
            return item.name.charAt(0).toUpperCase() === currentFilter;
        });
    }

    return filtered;
}

/**
 * Pull currentPage back into range after items are removed from allItems,
 * so emptying the last page falls back to the new last page instead of
 * rendering a blank grid with no pagination controls.
 */
function clampCurrentPage() {
    const totalPages = Math.max(1, Math.ceil(getFilteredItems().length / itemsPerPage));
    if (currentPage > totalPages) currentPage = totalPages;
}

/**
 * Get the paths of folder items currently visible on the active page.
 * @returns {Array<string>} Paths for the current page's folder items
 */
function getCurrentPagePaths() {
    const filteredItems = getFilteredItems();
    const startIndex = (currentPage - 1) * itemsPerPage;
    const endIndex = startIndex + itemsPerPage;
    return filteredItems.slice(startIndex, endIndex)
        .filter(item => item.type === 'folder')
        .map(item => item.path);
}

/**
 * Load and display the contents of a directory.
 * @param {string} path - The directory path to load.
 * @param {boolean} preservePage - If true, keep current page (for refresh). If false, reset to page 1 (default).
 */
async function loadDirectory(path, preservePage = false, forceRefresh = false) {
    if (isLoading) return;
    rememberScroll();

    // Cancel any ongoing background loading
    backgroundLoadingActive = false;
    hideLoadingMoreIndicator();

    // Cancel any in-flight batch requests from previous directory
    if (batchAbortController) {
        batchAbortController.abort();
        batchAbortController = null;
    }

    setLoading(true);
    currentPath = path;
    clearFileSelection();

    showDashboardForPath(path);

    try {
        const url = `/api/browse?path=${encodeURIComponent(path)}${forceRefresh ? '&refresh=true' : ''}`;
        const response = await fetch(url);
        if (!response.ok) {
            throw new Error(`HTTP error! status: ${response.status}`);
        }
        const data = await response.json();

        currentIsLibraryRoot = !data.parent;
        renderBreadcrumbs(data.current_path);

        applyFolderArt(data.header_image_url, data.overlay_image_url);

        // Process and store all items
        allItems = [];
        pinnedCover = data.pinned_cover || null;

        // Track paths that need metadata loaded asynchronously
        const pendingMetadataPaths = [];

        // Process directories
        if (data.directories) {
            data.directories.forEach(dir => {
                // Handle both string (old format) and object (new format with thumbnails)
                if (typeof dir === 'string') {
                    const itemPath = data.current_path ? `${data.current_path}/${dir}` : dir;
                    allItems.push({
                        name: dir,
                        type: 'folder',
                        path: itemPath,
                        hasThumbnail: false,
                        hasFiles: false,
                        folderCount: 0,
                        fileCount: 0,
                        metadataPending: true
                    });
                    pendingMetadataPaths.push(itemPath);
                } else {
                    const itemPath = data.current_path ? `${data.current_path}/${dir.name}` : dir.name;
                    const hasPendingMetadata = dir.folder_count === null || dir.folder_count === undefined;
                    const hasPendingThumbnail = !dir.has_thumbnail && dir.thumbnail_url === undefined;
                    allItems.push({
                        name: dir.name,
                        type: 'folder',
                        path: itemPath,
                        hasThumbnail: dir.has_thumbnail || false,
                        thumbnailUrl: dir.thumbnail_url,
                        hasFiles: dir.has_files || false,
                        folderCount: dir.folder_count || 0,
                        fileCount: dir.file_count || 0,
                        metadataPending: hasPendingMetadata,
                        thumbnailPending: hasPendingThumbnail
                    });
                    if (hasPendingMetadata) {
                        pendingMetadataPaths.push(itemPath);
                    }
                }
            });
        }

        // Process files
        if (data.files) {
            const hiddenFiles = new Set(['cvinfo']);
            data.files.forEach(file => {
                if (hiddenFiles.has(file.name.toLowerCase())) return;
                allItems.push({
                    name: file.name,
                    type: 'file',
                    // Prefer the indexed path from the server. Re-joining
                    // current_path + name can spell the same file differently,
                    // which orphans the exact-path-keyed reading position.
                    path: file.path || (data.current_path ? `${data.current_path}/${file.name}` : file.name),
                    size: file.size,
                    hasThumbnail: file.has_thumbnail,
                    thumbnailUrl: file.thumbnail_url,
                    hasComicinfo: file.has_comicinfo,
                    // ComicInfo <Number> for the issue badge. Authoritative
                    // where present; badgeIssueNumber falls back to the
                    // filename when it is not.
                    ciNumber: file.ci_number
                });
            });
        }

        // Reset to first page on new directory load (unless preserving page)
        if (!preservePage) {
            currentPage = 1;
        }

        // Reset filter and search when loading a new directory (unless preserving page)
        if (!preservePage) {
            currentFilter = 'all';
            gridSearchTerm = '';
            gridSearchRaw = '';
        }

        // Reset All Books mode when loading a new directory
        isAllBooksMode = false;
        allBooksData = null;

        // Reset Recently Added mode when loading a new directory
        isRecentlyAddedMode = false;

        // Reset Continue Reading mode when loading a new directory
        isContinueReadingMode = false;

        // Reset On the Stack mode when loading a new directory
        isOnTheStackMode = false;

        // Reset Missing XML mode when loading a new directory
        isMissingXmlMode = false;

        // Update main view button states
        updateMainViewButtons();

        // Update button visibility
        updateViewButtons(path);

        // A kept page (refresh, or a restored URL) may now be past the end.
        if (preservePage) clampCurrentPage();
        renderPage();
        syncNavUrl();

        // Load thumbnails asynchronously for folders that don't have them yet
        const pendingThumbnailPaths = allItems
            .filter(item => item.type === 'folder' && item.thumbnailPending)
            .map(item => item.path);

        // Use prioritized loading: visible page first, then background
        if (pendingMetadataPaths.length > 0 || pendingThumbnailPaths.length > 0) {
            if (window._browseMetaDebug) {
                const gridDataPaths = [...document.querySelectorAll('#file-grid [data-path]')]
                    .slice(0, 5)
                    .map(el => el.getAttribute('data-path'));
                console.log('[browse-metadata] requesting',
                    pendingMetadataPaths.slice(0, 5),
                    'gridDataPaths', gridDataPaths);
            }
            loadBatchDataPrioritized(pendingMetadataPaths, pendingThumbnailPaths);
        }

    } catch (error) {
        console.error('Error loading directory:', error);
        CLU.showError(error.message);
    } finally {
        setLoading(false);
    }
}

/**
 * Show/hide dashboard swiper sections based on path (only show at library root level).
 * Library section visibility is managed separately by renderGrid().
 */
function showDashboardForPath(path) {
    const dashboardSections = document.getElementById('dashboard-sections');
    if (dashboardSections) {
        const isRoot = !path || path === '/' ||
            (path.startsWith('/') && path.split('/').filter(Boolean).length <= 1);
        dashboardSections.querySelectorAll('.dashboard-section:not(#library-section)').forEach(el => {
            el.style.display = isRoot ? '' : 'none';
        });
    }
}

/**
 * Apply a folder's header image and page overlay; a missing URL clears it.
 */
function applyFolderArt(headerImageUrl, overlayImageUrl) {
    // Handle Header Image
    const headerImageContainer = document.getElementById('collection-header-image');
    if (headerImageContainer) {
        if (headerImageUrl) {
            headerImageContainer.innerHTML = `<img src="${headerImageUrl}" class="img-fluid rounded shadow-sm w-100" alt="Collection Header" style="max-height: 400px; object-fit: cover;">`;
            headerImageContainer.classList.remove('d-none');
        } else {
            headerImageContainer.classList.add('d-none');
            headerImageContainer.innerHTML = '';
        }
    }

    // Handle Overlay Background
    const mainElement = document.querySelector('main');
    if (mainElement) {
        if (overlayImageUrl) {
            // Apply background image overlay
            mainElement.style.backgroundImage = `url('${overlayImageUrl}')`;
            mainElement.style.backgroundSize = 'cover';
            mainElement.style.backgroundPosition = 'center top';
            mainElement.style.backgroundAttachment = 'fixed';
            mainElement.style.backgroundRepeat = 'no-repeat';
        } else {
            // Reset background if no overlay exists
            mainElement.style.backgroundImage = '';
            mainElement.style.backgroundSize = '';
            mainElement.style.backgroundPosition = '';
            mainElement.style.backgroundAttachment = '';
            mainElement.style.backgroundRepeat = '';
        }
    }
}

/**
 * Mark a batch of folder paths as having failed metadata load. Replaces the
 * persistent "Loading…" placeholder with an em-dash so cards never appear
 * stuck. The reason is exposed via the `title` attribute for debugging.
 */
function markBatchFailed(paths, reason) {
    paths.forEach(p => {
        const item = allItems.find(i => i.path === p);
        if (item) item.metadataPending = false;
        const gridItem = document.querySelector(`[data-path="${CSS.escape(p)}"]`);
        if (!gridItem) return;
        const metaEl = gridItem.querySelector('.item-meta');
        if (!metaEl) return;
        metaEl.classList.remove('metadata-loading');
        metaEl.classList.add('metadata-error');
        metaEl.textContent = '—';
        metaEl.title = `Metadata unavailable: ${reason}`;
    });
}

/**
 * Load metadata (folder/file counts) in parallel batches.
 * @param {Array<string>} paths - Directory paths that need metadata loaded
 * @param {AbortSignal} signal - AbortController signal for cancellation
 */
async function loadMetadataInBatches(paths, signal) {
    const BATCH_SIZE = 100; // Backend max is 100

    const batches = [];
    for (let i = 0; i < paths.length; i += BATCH_SIZE) {
        batches.push(paths.slice(i, i + BATCH_SIZE));
    }

    await Promise.all(batches.map(async (batch) => {
        try {
            const response = await fetch('/api/browse-metadata', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ paths: batch }),
                signal
            });

            if (!response.ok) {
                console.warn('[browse-metadata] non-2xx', response.status, batch.slice(0, 3));
                markBatchFailed(batch, `http-${response.status}`);
                return;
            }
            const data = await response.json();

            if (!data || !data.metadata) {
                console.warn('[browse-metadata] empty response', data, batch.slice(0, 3));
                markBatchFailed(batch, 'empty-response');
                return;
            }

            const matched = new Set();

            // Update allItems and DOM with received metadata
            Object.entries(data.metadata).forEach(([path, meta]) => {
                matched.add(path);

                const item = allItems.find(i => i.path === path);
                if (item) {
                    item.folderCount = meta.folder_count;
                    item.fileCount = meta.file_count;
                    item.hasFiles = meta.has_files;
                    item.metadataPending = false;
                }

                const gridItem = document.querySelector(`[data-path="${CSS.escape(path)}"]`);
                if (!gridItem) {
                    if (window._browseMetaDebug) {
                        const sample = [...document.querySelectorAll('[data-path]')]
                            .slice(0, 3)
                            .map(el => el.getAttribute('data-path'));
                        console.warn('[browse-metadata] no DOM match', { path, sampleDataPaths: sample });
                    }
                    return;
                }
                const metaEl = gridItem.querySelector('.item-meta');
                if (!metaEl) return;
                metaEl.classList.remove('metadata-loading');
                metaEl.classList.remove('metadata-error');
                metaEl.removeAttribute('title');
                const parts = [];
                if (meta.folder_count > 0) {
                    parts.push(`${meta.folder_count} folder${meta.folder_count !== 1 ? 's' : ''}`);
                }
                if (meta.file_count > 0) {
                    parts.push(`${meta.file_count} file${meta.file_count !== 1 ? 's' : ''}`);
                }
                metaEl.textContent = parts.length > 0 ? parts.join(' | ') : 'Empty';
            });

            // Any requested path not present in the response is a server-side
            // miss — fall back rather than leave the card stuck on "Loading…".
            const missing = batch.filter(p => !matched.has(p));
            if (missing.length > 0) {
                console.warn('[browse-metadata] missing keys in response', missing.slice(0, 3));
                markBatchFailed(missing, 'no-key-in-response');
            }
        } catch (error) {
            if (error && error.name === 'AbortError') return;
            console.error('Error loading metadata batch:', error);
            markBatchFailed(batch, `${error && error.name || 'Error'}:${error && error.message || error}`);
        }
    }));
}

// Requesting thumbnails for a folder that has none asks the server to generate
// art for it in the background. These are the delays, in ms, at which we look
// again for the result — spaced out because generation opens comic archives to
// build the covers it stacks. Running out of entries ends the chase; whatever
// was generated shows up on the next visit.
const AUTO_THUMBNAIL_RETRY_DELAYS_MS = [4000, 10000, 20000];

/**
 * Load folder thumbnails in parallel batches.
 * @param {Array<string>} paths - Directory paths that need thumbnails loaded
 * @param {AbortSignal} signal - AbortController signal for cancellation
 * @param {number} attempt - Retry round; 0 is the initial load
 */
async function loadThumbnailsInBatches(paths, signal, attempt = 0) {
    const BATCH_SIZE = 50; // Backend max is 50

    const batches = [];
    for (let i = 0; i < paths.length; i += BATCH_SIZE) {
        batches.push(paths.slice(i, i + BATCH_SIZE));
    }

    // Folders the server reported no art for — candidates for auto-generation.
    const stillMissing = [];

    await Promise.all(batches.map(async (batch) => {
        try {
            const response = await fetch('/api/browse-thumbnails', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ paths: batch }),
                signal
            });

            if (!response.ok) return;
            const data = await response.json();

            Object.entries(data.thumbnails).forEach(([path, thumbData]) => {
                const item = allItems.find(i => i.path === path);
                if (item) {
                    item.hasThumbnail = thumbData.has_thumbnail;
                    item.thumbnailUrl = thumbData.thumbnail_url;
                    item.thumbnailPending = false;
                }

                if (thumbData.has_thumbnail) {
                    const gridItem = document.querySelector(`[data-path="${CSS.escape(path)}"]`);
                    if (gridItem) {
                        const container = gridItem.querySelector('.thumbnail-container');
                        const img = gridItem.querySelector('.thumbnail');
                        const iconOverlay = gridItem.querySelector('.icon-overlay');

                        if (img && container) {
                            img.src = thumbData.thumbnail_url;
                            img.style.display = 'block';
                            container.classList.add('has-thumbnail');
                            if (iconOverlay) {
                                iconOverlay.style.display = 'none';
                            }
                        }
                    }
                } else {
                    stillMissing.push(path);
                }
            });
        } catch (error) {
            if (error.name === 'AbortError') return;
            console.error('Error loading thumbnails batch:', error);
        }
    }));

    scheduleAutoThumbnailRetry(stillMissing, signal, attempt);
}

/**
 * Look again for folders the server is generating art for.
 * @param {Array<string>} paths - Folders that came back without a thumbnail
 * @param {AbortSignal} signal - Cancelled when the user navigates elsewhere
 * @param {number} attempt - Round that just completed
 */
function scheduleAutoThumbnailRetry(paths, signal, attempt) {
    const delay = AUTO_THUMBNAIL_RETRY_DELAYS_MS[attempt];
    if (!paths.length || delay === undefined) return;
    if (signal && signal.aborted) return;

    setTimeout(() => {
        if (signal && signal.aborted) return;
        // Only chase folders still on screen. Navigating away or paging on
        // makes the request pointless, and loadDirectory aborts the signal
        // only on a fresh directory load, not on a page change.
        const onScreen = paths.filter(
            path => document.querySelector(`[data-path="${CSS.escape(path)}"]`)
        );
        if (!onScreen.length) return;
        loadThumbnailsInBatches(onScreen, signal, attempt + 1);
    }, delay);
}

/**
 * Orchestrate metadata and thumbnail loading with visible-page priority.
 * Loads the current page's data first, then background-loads the rest.
 */
async function loadBatchDataPrioritized(metadataPaths, thumbnailPaths) {
    if (batchAbortController) {
        batchAbortController.abort();
    }
    batchAbortController = new AbortController();
    const signal = batchAbortController.signal;

    // Determine which paths are on the currently visible page
    const visiblePaths = new Set(getCurrentPagePaths());

    const visibleMetadata = metadataPaths.filter(p => visiblePaths.has(p));
    const remainingMetadata = metadataPaths.filter(p => !visiblePaths.has(p));
    const visibleThumbnails = thumbnailPaths.filter(p => visiblePaths.has(p));
    const remainingThumbnails = thumbnailPaths.filter(p => !visiblePaths.has(p));

    // Phase 1: Load visible page data (metadata + thumbnails in parallel)
    const visiblePromises = [];
    if (visibleMetadata.length > 0) visiblePromises.push(loadMetadataInBatches(visibleMetadata, signal));
    if (visibleThumbnails.length > 0) visiblePromises.push(loadThumbnailsInBatches(visibleThumbnails, signal));
    await Promise.all(visiblePromises);

    // Phase 2: Load remaining data in background
    if (signal.aborted) return;
    const remainingPromises = [];
    if (remainingMetadata.length > 0) remainingPromises.push(loadMetadataInBatches(remainingMetadata, signal));
    if (remainingThumbnails.length > 0) remainingPromises.push(loadThumbnailsInBatches(remainingThumbnails, signal));
    await Promise.all(remainingPromises);
}

/**
 * Load metadata and thumbnails for currently visible page items that are still pending.
 * Called on page change, items-per-page change, and filter/search changes.
 */
function loadVisiblePageData() {
    const visiblePaths = getCurrentPagePaths();

    const pendingMetadata = visiblePaths.filter(path => {
        const item = allItems.find(i => i.path === path);
        return item && item.metadataPending;
    });
    const pendingThumbnails = visiblePaths.filter(path => {
        const item = allItems.find(i => i.path === path);
        return item && item.thumbnailPending;
    });

    if (pendingMetadata.length === 0 && pendingThumbnails.length === 0) return;

    if (!batchAbortController || batchAbortController.signal.aborted) {
        batchAbortController = new AbortController();
    }
    const signal = batchAbortController.signal;

    const promises = [];
    if (pendingMetadata.length > 0) promises.push(loadMetadataInBatches(pendingMetadata, signal));
    if (pendingThumbnails.length > 0) promises.push(loadThumbnailsInBatches(pendingThumbnails, signal));
    Promise.all(promises);
}

/**
 * Update main view button states (Directory View vs Recently Added)
 */
function updateMainViewButtons() {
    const directoryViewBtn = document.getElementById('directoryViewBtn');
    const recentlyAddedBtn = document.getElementById('recentlyAddedBtn');

    if (!directoryViewBtn || !recentlyAddedBtn) return;

    if (isRecentlyAddedMode) {
        directoryViewBtn.classList.remove('btn-primary');
        directoryViewBtn.classList.add('btn-outline-primary');
        recentlyAddedBtn.classList.remove('btn-outline-primary');
        recentlyAddedBtn.classList.add('btn-primary');
    } else {
        directoryViewBtn.classList.remove('btn-outline-primary');
        directoryViewBtn.classList.add('btn-primary');
        recentlyAddedBtn.classList.remove('btn-primary');
        recentlyAddedBtn.classList.add('btn-outline-primary');
    }
}

/**
 * Update view toggle button visibility based on current path and mode
 * @param {string} path - Current directory path
 */
function updateViewButtons(path) {
    const allBooksBtn = document.getElementById('allBooksBtn');
    const missingXmlBtn = document.getElementById('missingXmlBtn');
    const rescanMissingXmlBtn = document.getElementById('rescanMissingXmlBtn');
    const folderViewBtn = document.getElementById('folderViewBtn');
    const viewToggleButtons = document.getElementById('viewToggleButtons');

    if (!allBooksBtn || !folderViewBtn || !viewToggleButtons) return;

    if (isRecentlyAddedMode) {
        // In Recently Added mode: show Folder View button to return to dashboard
        viewToggleButtons.style.display = 'block';
        allBooksBtn.style.display = 'none';
        if (missingXmlBtn) missingXmlBtn.style.display = 'none';
        if (rescanMissingXmlBtn) rescanMissingXmlBtn.style.display = 'none';
        folderViewBtn.style.display = 'inline-block';
    } else if (isMissingXmlMode) {
        // In Missing XML mode: hide All Books and Missing XML, show Rescan + Folder View
        viewToggleButtons.style.display = 'block';
        allBooksBtn.style.display = 'none';
        if (missingXmlBtn) missingXmlBtn.style.display = 'none';
        if (rescanMissingXmlBtn) rescanMissingXmlBtn.style.display = 'inline-block';
        folderViewBtn.style.display = 'inline-block';
    } else if (isAllBooksMode) {
        // In All Books mode: hide All Books, show Folder View
        viewToggleButtons.style.display = 'block';
        allBooksBtn.style.display = 'none';
        if (missingXmlBtn) missingXmlBtn.style.display = 'none';
        if (rescanMissingXmlBtn) rescanMissingXmlBtn.style.display = 'none';
        folderViewBtn.style.display = 'inline-block';
    } else {
        // In Folder mode: show All Books and Missing XML (if not root), hide Folder View
        viewToggleButtons.style.display = 'block';
        if (path === '' || path === '/') {
            allBooksBtn.style.display = 'none';
            if (missingXmlBtn) missingXmlBtn.style.display = 'none';
        } else {
            allBooksBtn.style.display = 'inline-block';
            if (missingXmlBtn) missingXmlBtn.style.display = 'inline-block';
        }
        if (rescanMissingXmlBtn) rescanMissingXmlBtn.style.display = 'none';
        folderViewBtn.style.display = 'none';
    }
}

/**
 * Enter All Books mode at the current directory.
 * Server-side pagination — every page click, search keystroke, letter
 * filter, and per-page change re-fetches a small slice from the API.
 *
 * @param {boolean} preservePage - If true, keep currentPage/currentFilter/search.
 */
async function loadAllBooks(preservePage = false) {
    if (isLoading) return;
    rememberScroll();

    folderViewPath = currentPath;  // Save current path to return to
    isAllBooksMode = true;

    if (!preservePage) {
        currentPage = 1;
        currentFilter = 'all';
        gridSearchTerm = '';
        gridSearchRaw = '';
    }

    updateMainViewButtons();
    updateViewButtons(currentPath);
    syncNavUrl();

    await fetchAllBooksPage();
}

/**
 * Fetch one page of the All Books listing from the server.
 * Uses currentPath, currentPage, itemsPerPage, currentFilter, gridSearchTerm
 * as inputs. Cancels any in-flight previous fetch.
 */
async function fetchAllBooksPage(opts) {
    if (!isAllBooksMode) return;

    // A "soft" load is an in-place page change: dim the grid rather than tearing it down,
    // so the sticky pager doesn't disappear and the page doesn't jump. Only meaningful
    // when a grid is already on screen — the first load still gets the full spinner.
    const gridEl = document.getElementById('file-grid');
    const soft = !!(opts && opts.soft) && !!gridEl && gridEl.childElementCount > 0;

    const offset = Math.max(0, (currentPage - 1) * itemsPerPage);
    const params = new URLSearchParams({
        path: currentPath || '',
        offset: String(offset),
        limit: String(itemsPerPage),
    });
    if (currentFilter && currentFilter !== 'all') {
        params.set('letter', currentFilter);
    }
    if (gridSearchTerm) {
        params.set('search', gridSearchTerm);
    }

    // Cancel any in-flight previous fetch (rapid clicks)
    if (allBooksAbort) {
        try { allBooksAbort.abort(); } catch (_) { /* ignore */ }
    }
    const ctrl = new AbortController();
    allBooksAbort = ctrl;
    const timeoutId = setTimeout(() => ctrl.abort(), 30000);

    if (soft) setPageBusy(true); else setLoading(true);
    try {
        const response = await fetch(`/api/browse-recursive?${params.toString()}`, { signal: ctrl.signal });
        if (!response.ok) {
            throw new Error(`HTTP error! status: ${response.status}`);
        }

        const data = await response.json();
        allBooksData = data;
        allBooksTotal = data.total || 0;
        allBooksLetters = Array.isArray(data.letters) ? data.letters : [];
        allBooksUnnarrowed = typeof data.all_total === 'number' ? data.all_total : null;

        const lastPage = Math.max(1, Math.ceil(allBooksTotal / itemsPerPage));
        if (allBooksTotal === 0) {
            // Nothing matches, so page 1 is the only page; keeping a restored
            // page 3 would carry it into the next search.
            currentPage = 1;
        } else if (currentPage > lastPage) {
            // A restored page can be past the end if the library shrank.
            // Re-fetch inline rather than on a timer, so a caller awaiting
            // this (restoreNavState) resumes only once the real page is in.
            // The nested fetch takes over allBooksAbort, so this one's
            // finally leaves the loading state to it.
            currentPage = lastPage;
            await fetchAllBooksPage(opts);
            return;
        }

        // Map backend snake_case to frontend camelCase (the server returns
        // absolute, indexed paths).
        const hiddenFiles = new Set(['cvinfo']);
        allItems = (data.files || [])
            .filter(file => !hiddenFiles.has(file.name.toLowerCase()))
            .map(file => ({
                ...file,
                hasThumbnail: file.has_thumbnail,
                thumbnailUrl: file.thumbnail_url,
                hasComicinfo: file.has_comicinfo,
                // Carried by the ...file spread too, but named explicitly so the
                // badge reads one camelCase key across every feeder mode.
                ciNumber: file.ci_number,
            }));

        renderPage();
        syncNavUrl();
    } catch (error) {
        if (error && error.name === 'AbortError') {
            // Superseded by a newer fetch (or timeout) — silent
            return;
        }
        console.error('Error loading all books:', error);
        CLU.showError('Failed to load all books: ' + error.message);
        isAllBooksMode = false;
        allBooksData = null;
        allBooksTotal = 0;
        allBooksLetters = [];
        updateViewButtons(currentPath);
    } finally {
        clearTimeout(timeoutId);
        // Rapid clicks supersede this fetch; let the newest one own the loading state
        // rather than clearing the indicator a newer request just set.
        const isCurrent = allBooksAbort === ctrl;
        if (isCurrent) allBooksAbort = null;
        if (isCurrent || !soft) {
            if (soft) setPageBusy(false); else setLoading(false);
        }
    }
}

/**
 * Load remaining books in the background
 * @param {Array} allFiles - All files to load
 * @param {number} startIndex - Index to start from
 */
async function loadRemainingBooksInBackground(allFiles, startIndex) {
    backgroundLoadingActive = true;
    const batchSize = 200; // Load 200 items at a time for better performance
    let currentIndex = startIndex;
    let lastRenderTime = Date.now();

    while (currentIndex < allFiles.length && backgroundLoadingActive) {
        // Wait a bit to not block the UI
        await new Promise(resolve => setTimeout(resolve, 200));

        // Check if loading was cancelled
        if (!backgroundLoadingActive) {
            break;
        }

        // Add next batch
        const endIndex = Math.min(currentIndex + batchSize, allFiles.length);
        const newItems = allFiles.slice(currentIndex, endIndex);

        // Add to allItems
        allItems = allItems.concat(newItems);

        // Update loading indicator
        updateLoadingMoreIndicator(allItems.length, allFiles.length);

        // Only update pagination/filter bar, not the entire grid
        // This prevents thumbnails from reloading
        const now = Date.now();
        if (now - lastRenderTime > 1000) { // Update UI at most once per second
            updatePaginationOnly();
            updateFilterBar();
            lastRenderTime = now;
        }

        currentIndex = endIndex;
    }

    // Final update when complete
    if (backgroundLoadingActive) {
        updatePaginationOnly();
        updateFilterBar();
    }

    // Hide loading indicator when done
    backgroundLoadingActive = false;
    hideLoadingMoreIndicator();
}

/**
 * Update pagination controls without re-rendering the grid
 */
function updatePaginationOnly() {
    const filteredItems = getFilteredItems();
    renderPagination(filteredItems.length);
}

/**
 * Show loading indicator for remaining items
 * @param {number} loaded - Number of items loaded
 * @param {number} total - Total number of items
 */
function showLoadingMoreIndicator(loaded, total) {
    const grid = document.getElementById('file-grid');
    let indicator = document.getElementById('loading-more-indicator');

    if (!indicator) {
        indicator = document.createElement('div');
        indicator.id = 'loading-more-indicator';
        indicator.className = 'alert alert-info mt-3';
        indicator.style.textAlign = 'center';
        grid.parentNode.insertBefore(indicator, grid.nextSibling);
    }

    indicator.innerHTML = `
        <div class="d-flex align-items-center justify-content-center">
            <div class="spinner-border spinner-border-sm me-2" role="status">
                <span class="visually-hidden">Loading...</span>
            </div>
            <span>Loading books... ${loaded} of ${total}</span>
        </div>
    `;
    indicator.style.display = 'block';
}

/**
 * Update loading indicator with current progress
 * @param {number} loaded - Number of items loaded
 * @param {number} total - Total number of items
 */
function updateLoadingMoreIndicator(loaded, total) {
    const indicator = document.getElementById('loading-more-indicator');
    if (indicator) {
        indicator.innerHTML = `
            <div class="d-flex align-items-center justify-content-center">
                <div class="spinner-border spinner-border-sm me-2" role="status">
                    <span class="visually-hidden">Loading...</span>
                </div>
                <span>Loading books... ${loaded} of ${total}</span>
            </div>
        `;
    }
}

/**
 * Hide loading indicator
 */
function hideLoadingMoreIndicator() {
    const indicator = document.getElementById('loading-more-indicator');
    if (indicator) {
        // Add fade-out animation
        indicator.classList.add('fade-out');

        // Remove it after animation completes
        setTimeout(() => {
            if (indicator && indicator.parentNode) {
                indicator.parentNode.removeChild(indicator);
            }
        }, 300);
    }
}

/**
 * Load all comics missing ComicInfo.xml from current directory
 */
async function loadMissingXml(preservePage = false) {
    if (isLoading) return;
    rememberScroll();

    setLoading(true);
    folderViewPath = currentPath;
    isMissingXmlMode = true;

    try {
        const response = await fetch(`/api/missing-xml?path=${encodeURIComponent(currentPath)}`);
        if (!response.ok) {
            throw new Error(`HTTP error! status: ${response.status}`);
        }

        const data = await response.json();

        allItems = data.files.map(file => ({
            name: file.name,
            path: file.path,
            size: file.size,
            type: 'file',
            hasThumbnail: file.has_thumbnail,
            thumbnailUrl: file.thumbnail_url,
            hasComicinfo: file.has_comicinfo
        }));

        if (!preservePage) {
            currentPage = 1;
            currentFilter = 'all';
            gridSearchTerm = '';
            gridSearchRaw = '';
        }

        updateBreadcrumb('Missing XML');

        document.getElementById('gridFilterButtons').hidden = true;

        const searchInput = document.querySelector('#gridSearchRow input');
        if (searchInput) {
            CLU.setSearchLabel(searchInput, gridSearchLabel());
        }

        const dashboardSections = document.getElementById('dashboard-sections');
        if (dashboardSections) {
            dashboardSections.querySelectorAll('.dashboard-section:not(#library-section)').forEach(el => {
                el.style.display = 'none';
            });
        }

        updateMainViewButtons();
        updateViewButtons(currentPath);
        if (preservePage) clampCurrentPage();
        renderPage();
        syncNavUrl();
        setLoading(false);

    } catch (error) {
        console.error('Error loading missing XML files:', error);
        CLU.showError('Failed to load missing XML files: ' + error.message);
        isMissingXmlMode = false;
        updateViewButtons(currentPath);
        setLoading(false);
    }
}

/**
 * Force a rescan of every file currently flagged as missing ComicInfo.xml.
 * Picks up files where the XML was added externally without bumping mtime
 * (the normal incremental scan would skip those).
 */
async function rescanMissingXml() {
    const btn = document.getElementById('rescanMissingXmlBtn');
    if (btn) btn.disabled = true;

    try {
        const response = await fetch('/api/metadata/rescan-missing-xml', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' }
        });
        const data = await response.json();

        if (response.ok && data.success) {
            const queued = data.queued || 0;
            if (queued === 0) {
                CLU.showToast('Rescan', 'No files need rescanning.', 'info');
            } else {
                CLU.showToast(
                    'Rescan started',
                    `Re-checking ${queued} file(s) in the background. Refresh in a moment to see updated results.`,
                    'info'
                );
            }
        } else {
            CLU.showError(data.error || 'Failed to start rescan');
        }
    } catch (error) {
        console.error('Error starting missing-XML rescan:', error);
        CLU.showError('Failed to start rescan: ' + error.message);
    } finally {
        if (btn) btn.disabled = false;
    }
}

/**
 * Return to normal folder view from All Books mode
 */
function returnToFolderView() {
    // Cancel any ongoing background loading
    backgroundLoadingActive = false;
    hideLoadingMoreIndicator();

    isAllBooksMode = false;
    isRecentlyAddedMode = false;
    isContinueReadingMode = false;
    isOnTheStackMode = false;
    isMissingXmlMode = false;
    allBooksData = null;
    loadDirectory(folderViewPath);
}

/**
 * Load directory view mode (default view)
 */
function loadDirectoryView() {
    // If we're already in directory mode and not in a special mode, do nothing
    if (!inUnsyncedView()) {
        return;
    }

    // Exit special modes
    isRecentlyAddedMode = false;
    isContinueReadingMode = false;
    isOnTheStackMode = false;

    // Return to the last folder view
    if (folderViewPath) {
        loadDirectory(folderViewPath);
    } else {
        loadDirectory('');
    }
}

/**
 * Load recently added files (last 100 files)
 * @param {boolean} preservePage - If true, keep current page (for refresh). If false, reset to page 1 (default).
 */
async function loadRecentlyAdded(preservePage = false) {
    if (isLoading) return;

    setLoading(true);
    folderViewPath = currentPath; // Save current path to return to
    isRecentlyAddedMode = true;

    try {
        const response = await fetch('/list-recent-files?limit=100');
        if (!response.ok) {
            throw new Error(`HTTP error! status: ${response.status}`);
        }

        const data = await response.json();

        // Map the files to grid format
        const recentFiles = data.files.map(file => ({
            name: file.file_name,
            path: file.file_path,
            size: file.file_size,
            type: 'file',
            hasThumbnail: file.file_path.toLowerCase().endsWith('.cbz') || file.file_path.toLowerCase().endsWith('.cbr'),
            thumbnailUrl: file.file_path.toLowerCase().endsWith('.cbz') || file.file_path.toLowerCase().endsWith('.cbr')
                ? `/api/thumbnail?path=${encodeURIComponent(file.file_path)}`
                : null,
            addedAt: file.added_at
        }));

        allItems = recentFiles;
        if (!preservePage) {
            currentPage = 1;
            currentFilter = 'all';
            gridSearchTerm = '';
            gridSearchRaw = '';
        }

        // Update breadcrumb
        updateBreadcrumb('Recently Added');

        // Hide filter buttons and show search
        document.getElementById('gridFilterButtons').hidden = true;

        // Update search placeholder
        const searchInput = document.querySelector('#gridSearchRow input');
        if (searchInput) {
            CLU.setSearchLabel(searchInput, gridSearchLabel());
        }

        // Hide dashboard swiper sections (not library)
        const dashboardSections = document.getElementById('dashboard-sections');
        if (dashboardSections) {
            dashboardSections.querySelectorAll('.dashboard-section:not(#library-section)').forEach(el => {
                el.style.display = 'none';
            });
        }

        // Show Folder View button to allow returning to dashboard
        const viewToggleButtons = document.getElementById('viewToggleButtons');
        const folderViewBtn = document.getElementById('folderViewBtn');
        const allBooksBtn = document.getElementById('allBooksBtn');
        if (viewToggleButtons && folderViewBtn) {
            viewToggleButtons.style.display = 'block';
            folderViewBtn.style.display = 'inline-block';
            if (allBooksBtn) allBooksBtn.style.display = 'none';
        }

        renderPage();
        setLoading(false);

    } catch (error) {
        console.error('Error loading recently added files:', error);
        CLU.showError('Failed to load recently added files: ' + error.message);
        isRecentlyAddedMode = false;
        setLoading(false);
    }
}

/**
 * 'YYYY-MM-DD' as a local date. new Date('2026-11-18') is UTC midnight, which
 * prints as the 17th anywhere west of Greenwich.
 */
function formatStoreDate(storeDate) {
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(storeDate || '');
    if (!m) return '';
    return new Date(+m[1], +m[2] - 1, +m[3]).toLocaleDateString(undefined, {
        year: 'numeric', month: 'short', day: 'numeric'
    });
}

/**
 * Load continue reading items in full-page grid view (View All)
 */
async function loadContinueReading(preservePage = false) {
    if (isLoading) return;

    setLoading(true);
    folderViewPath = currentPath; // Save current path to return to
    isContinueReadingMode = true;

    try {
        const response = await fetch('/api/continue-reading?limit=100');
        if (!response.ok) {
            throw new Error(`HTTP error! status: ${response.status}`);
        }

        const data = await response.json();

        // Map the items to grid format
        const continueReadingFiles = (data.items || []).map(item => ({
            name: item.file_name,
            path: item.comic_path,
            type: 'file',
            hasThumbnail: true,
            thumbnailUrl: `/api/thumbnail?path=${encodeURIComponent(item.comic_path)}`,
            pageNumber: item.page_number,
            totalPages: item.total_pages,
            progressPercent: item.progress_percent,
            updatedAt: item.updated_at
        }));

        allItems = continueReadingFiles;
        if (!preservePage) {
            currentPage = 1;
            currentFilter = 'all';
            gridSearchTerm = '';
            gridSearchRaw = '';
        }

        // Update breadcrumb
        updateBreadcrumb('Continue Reading');

        // Hide filter buttons and show search
        document.getElementById('gridFilterButtons').hidden = true;

        // Update search placeholder
        const searchInput = document.querySelector('#gridSearchRow input');
        if (searchInput) {
            CLU.setSearchLabel(searchInput, gridSearchLabel());
        }

        // Hide dashboard swiper sections (not library)
        const dashboardSections = document.getElementById('dashboard-sections');
        if (dashboardSections) {
            dashboardSections.querySelectorAll('.dashboard-section:not(#library-section)').forEach(el => {
                el.style.display = 'none';
            });
        }

        // Show Folder View button to allow returning to dashboard
        const viewToggleButtons = document.getElementById('viewToggleButtons');
        const folderViewBtn = document.getElementById('folderViewBtn');
        const allBooksBtn = document.getElementById('allBooksBtn');
        if (viewToggleButtons && folderViewBtn) {
            viewToggleButtons.style.display = 'block';
            folderViewBtn.style.display = 'inline-block';
            if (allBooksBtn) allBooksBtn.style.display = 'none';
        }

        renderPage();
        setLoading(false);

    } catch (error) {
        console.error('Error loading continue reading items:', error);
        CLU.showError('Failed to load continue reading items: ' + error.message);
        isContinueReadingMode = false;
        setLoading(false);
    }
}


/**
 * Render the current page of items.
 */
function renderPage() {
    // While a search or letter narrows the grid, the dashboard shelves above
    // it (Recently Added, Discover...) step aside so the results, or the
    // no-matches state, are what you see first.
    const shelves = document.getElementById('dashboard-sections');
    if (shelves) {
        shelves.classList.toggle('clu-narrowing',
            !!gridSearchTerm || (!!currentFilter && currentFilter !== 'all'));
    }
    if (isAllBooksMode) {
        // Server has already filtered, sorted, and sliced — render directly.
        renderGrid(allItems);
        renderPagination(allBooksTotal);
        const everything = allBooksUnnarrowed;
        updateCollectionCount(everything == null ? allBooksTotal : everything, allBooksTotal);
        updateFilterBar();
        return;
    }

    const filteredItems = getFilteredItems();

    const startIndex = (currentPage - 1) * itemsPerPage;
    const endIndex = startIndex + itemsPerPage;
    const pageItems = filteredItems.slice(startIndex, endIndex);

    renderGrid(pageItems);
    renderPagination(filteredItems.length);
    updateCollectionCount(allItems.length, filteredItems.length);
    updateFilterBar();
}

/**
 * What the grid's search box matches, by view. Folder views filter the names
 * on the page; All Books asks the server, which matches file names and series.
 * @returns {string} The box's accessible name; the placeholder adds an ellipsis
 */
function gridSearchLabel() {
    if (isMissingXmlMode) return 'Search files missing ComicInfo.xml';
    if (isRecentlyAddedMode) return 'Search recently added files';
    if (isContinueReadingMode) return 'Search in-progress comics';
    if (isOnTheStackMode) return 'Search next issues';
    if (isAllBooksMode) return 'Search file names and series';
    return 'Search files and folders';
}

/**
 * Toolbar count. `everything` is the unfiltered size of the view, `matching`
 * what the search and letter leave. A paged list reads "Showing a–b of N" (N
 * the filtered total, as the pager says); a narrowed list that fits one page
 * reads "Showing n of N". All Books only knows the server's filtered total.
 * @param {number} everything
 * @param {number} matching
 */
function updateCollectionCount(everything, matching) {
    const el = document.getElementById('collectionCount');
    if (!el) return;
    const special = isAllBooksMode || isRecentlyAddedMode || isContinueReadingMode ||
        isOnTheStackMode || isMissingXmlMode;
    const opts = special
        ? { total: matching, noun: 'files', one: 'file' }
        : { total: matching, noun: 'items', one: 'item' };
    if (matching > itemsPerPage) {
        opts.first = (currentPage - 1) * itemsPerPage + 1;
        opts.last = Math.min(currentPage * itemsPerPage, matching);
    } else if (matching !== everything) {
        opts.total = everything;
        opts.shown = matching;
    }
    CLU.setCount(el, opts);
}

/**
 * The no-matches state's button: empties the search, and the letter too when
 * a letter is what is narrowing the list ("Clear filters").
 * @param {boolean} clearLetter
 */
function clearGridNarrowing(clearLetter) {
    // Dropping the box (updateFilterBar draws a fresh one) rather than
    // emptying it: CLU.bindSearch remembers the last value it ran.
    const searchRow = document.getElementById('gridSearchRow');
    if (searchRow) searchRow.innerHTML = '';
    gridSearchRaw = '';
    gridSearchTerm = '';
    if (clearLetter) currentFilter = 'all';
    currentPage = 1;
    if (isAllBooksMode) {
        fetchAllBooksPage();
        return;
    }
    renderPage();
    loadVisiblePageData();
    syncNavUrl();
}

/**
 * Render the file and folder grid.
 * @param {Array} items - The list of items to render.
 */
function renderGrid(items) {
    const grid = document.getElementById('file-grid');
    const emptyState = document.getElementById('empty-state');
    const template = document.getElementById('grid-item-template');
    const librarySection = document.getElementById('library-section');

    // Filter out internal metadata files that should never appear in the UI
    const hiddenNames = new Set(['cvinfo']);
    items = items.filter(item => !hiddenNames.has(item.name.toLowerCase()));

    // Dispose tooltips before clearing the grid to prevent memory leaks
    disposeNameTooltips(grid);
    grid.innerHTML = '';

    // Show library section (empty-state and file-grid are inside it)
    if (librarySection) librarySection.style.display = 'block';

    // "Nothing here" and "the search or letter hid it all" are different states.
    const noMatchesEl = document.getElementById('no-matches');
    if (noMatchesEl) noMatchesEl.replaceChildren();
    const narrowed = !!gridSearchTerm || currentFilter !== 'all';
    if (items.length === 0 && narrowed && (allItems.length > 0 || isAllBooksMode)) {
        grid.style.display = 'none';
        emptyState.style.display = 'none';
        const hint = document.getElementById('selectionHint');
        if (hint) hint.style.display = 'none';
        if (noMatchesEl) {
            const letterOn = currentFilter !== 'all';
            noMatchesEl.appendChild(CLU.noMatches({
                noun: 'items', query: gridSearchRaw, filtered: letterOn,
                onClear: () => clearGridNarrowing(letterOn),
            }));
        }
        return;
    }

    if (items.length === 0 && allItems.length === 0) {
        grid.style.display = 'none';
        emptyState.style.display = 'block';
        const hint = document.getElementById('selectionHint');
        if (hint) hint.style.display = 'none';
        return;
    }

    grid.style.display = 'grid';
    emptyState.style.display = 'none';

    // Create document fragment for better performance
    const fragment = document.createDocumentFragment();

    items.forEach(item => {
        const clone = template.content.cloneNode(true);
        const gridItem = clone.querySelector('.grid-item');
        const img = clone.querySelector('.thumbnail');
        const iconOverlay = clone.querySelector('.icon-overlay');
        const icon = iconOverlay.querySelector('i');
        const nameEl = clone.querySelector('.item-name');
        const metaEl = clone.querySelector('.item-meta');
        const listIcon = clone.querySelector('.list-icon');
        if (listIcon) {
            // The Text layout's only picture. Comics and other files differ by
            // hasThumbnail, the same test that picks the card art below.
            listIcon.classList.add(item.type === 'folder' ? 'bi-folder-fill'
                : item.hasThumbnail ? 'bi-file-earmark' : 'bi-file-earmark-text');
        }

        const actionsDropdown = clone.querySelector('.item-actions');

        // Set content
        nameEl.textContent = item.name;
        nameEl.title = item.name;

        // Determine if we're at root level (folders directly off a library root)
        const isRootLevel = !currentPath || currentIsLibraryRoot;

        if (item.type === 'folder') {
            gridItem.classList.add('folder');

            // Add data-path for progressive metadata updates
            gridItem.setAttribute('data-path', item.path);

            // Build folder metadata string showing counts (or loading state)
            if (item.metadataPending) {
                metaEl.textContent = 'Loading...';
                metaEl.classList.add('metadata-loading');
            } else {
                const parts = [];
                if (item.folderCount > 0) {
                    parts.push(`${item.folderCount} folder${item.folderCount !== 1 ? 's' : ''}`);
                }
                if (item.fileCount > 0) {
                    parts.push(`${item.fileCount} file${item.fileCount !== 1 ? 's' : ''}`);
                }
                metaEl.textContent = parts.length > 0 ? parts.join(' | ') : 'Empty';
            }

            // Hide info button for folders
            const infoButton = clone.querySelector('.info-button');
            if (infoButton) infoButton.style.display = 'none';

            // Add root-folder class for CSS targeting
            if (isRootLevel) {
                gridItem.classList.add('root-folder');
            }

            // Handle favorite button for root-level folders only
            const favoriteButton = clone.querySelector('.favorite-button');
            if (favoriteButton) {
                if (isRootLevel) {
                    favoriteButton.style.display = 'flex';

                    // Check if this folder is already favorited
                    if (window.favoritePaths && window.favoritePaths.has(item.path)) {
                        favoriteButton.classList.add('favorited');
                        const favIcon = favoriteButton.querySelector('i');
                        if (favIcon) favIcon.className = 'bi bi-bookmark-heart-fill';
                        favoriteButton.title = 'Remove from Favorites';
                    }

                    favoriteButton.onclick = (e) => {
                        e.stopPropagation();
                        e.preventDefault();
                        togglePublisherFavorite(item.path, item.name, favoriteButton);
                    };
                } else {
                    favoriteButton.style.display = 'none';
                }
            }

            // Handle "To Read" button for non-root items (folders and files)
            const toReadButton = clone.querySelector('.to-read-button');
            if (toReadButton) {
                if (!isRootLevel) {
                    toReadButton.style.display = 'flex';

                    // Check if this item is already in "To Read" list
                    if (window.toReadPaths && window.toReadPaths.has(item.path)) {
                        toReadButton.classList.add('marked');
                        const toReadIcon = toReadButton.querySelector('i');
                        if (toReadIcon) toReadIcon.className = 'bi bi-bookmark';
                        toReadButton.title = 'Remove from To Read';
                    }

                    toReadButton.onclick = (e) => {
                        e.stopPropagation();
                        e.preventDefault();
                        toggleToRead(item.path, item.name, item.type, toReadButton);
                    };
                } else {
                    toReadButton.style.display = 'none';
                }
            }

            // Show actions menu for all folders:
            // - Root level: Only Missing File Check
            // - Non-root level: Full menu (Generate Thumbnail, Missing File Check, Delete)
            if (actionsDropdown) {
                const btn = actionsDropdown.querySelector('button');
                if (btn) {
                    btn.onclick = (e) => {
                        e.stopPropagation();
                        // Bootstrap handles the dropdown toggle automatically
                    };
                }

                // Close dropdown on mouse leave with a small delay
                let leaveTimeout;
                actionsDropdown.onmouseleave = () => {
                    leaveTimeout = setTimeout(() => {
                        if (btn) {
                            const dropdown = bootstrap.Dropdown.getInstance(btn);
                            if (dropdown) {
                                dropdown.hide();
                            }
                        }
                    }, 300);
                };

                // Cancel the close if mouse re-enters
                actionsDropdown.onmouseenter = () => {
                    if (leaveTimeout) {
                        clearTimeout(leaveTimeout);
                    }
                };

                // Replace menu items with folder-specific options
                const dropdownMenu = actionsDropdown.querySelector('.dropdown-menu');
                if (dropdownMenu) {
                    // If at root level, show Missing File Check, Scan Files, and Generate All Missing Thumbnails
                    if (isRootLevel) {
                        dropdownMenu.innerHTML = `
                            <li><a class="dropdown-item folder-action-custom-cover" href="#"><i class="bi bi-palette"></i> Choose Custom Cover…</a></li>
                            <li><a class="dropdown-item folder-action-gen-all-thumbs" href="#"><i class="bi bi-images"></i> Generate All Missing Thumbnails</a></li>
                            <li><a class="dropdown-item folder-action-regen-all-thumbs text-danger" href="#"><i class="bi bi-arrow-repeat"></i> Regenerate All Thumbnails</a></li>
                            <li><a class="dropdown-item folder-action-scan" href="#"><i class="bi bi-arrow-clockwise"></i> Scan Files</a></li>
                            <li><a class="dropdown-item folder-action-fetch-metadata" href="#"><i class="bi bi-cloud-download"></i> Fetch All Metadata</a></li>
                            <li><a class="dropdown-item folder-action-missing" href="#"><i class="bi bi-file-earmark-text"></i> Missing File Check</a></li>
                        `;
                    } else {
                        // For folders with files, show full menu
                        dropdownMenu.innerHTML = `
                        <li><a class="dropdown-item folder-action-thumbnail" href="#"><i class="bi bi-image"></i> Generate Thumbnail</a></li>
                        <li><a class="dropdown-item folder-action-custom-cover" href="#"><i class="bi bi-palette"></i> Choose Custom Cover…</a></li>
                        <li><a class="dropdown-item folder-action-scan" href="#"><i class="bi bi-arrow-clockwise"></i> Scan Files</a></li>
                        <li><a class="dropdown-item folder-action-fetch-metadata" href="#"><i class="bi bi-cloud-download"></i> Fetch All Metadata</a></li>
                        <li><a class="dropdown-item folder-action-missing" href="#"><i class="bi bi-file-earmark-text"></i> Missing File Check</a></li>
                        <li><a class="dropdown-item folder-action-update-xml" href="#"><i class="bi bi-filetype-xml"></i> Update XML</a></li>
                        <li><a class="dropdown-item folder-action-series-json" href="#"><i class="bi bi-file-earmark-code"></i> Create/Update series.json</a></li>
                        <li><a class="dropdown-item folder-action-pull-list" href="#"><i class="bi bi-list-check"></i> Add to Pull List</a></li>
                        <li><hr class="dropdown-divider"></li>
                        <li><a class="dropdown-item folder-action-delete text-danger" href="#"><i class="bi bi-trash"></i> Delete</a></li>
                        `;

                        // Bind Generate Thumbnail action
                        const thumbnailAction = dropdownMenu.querySelector('.folder-action-thumbnail');
                        if (thumbnailAction) {
                            thumbnailAction.onclick = (e) => {
                                e.preventDefault();
                                e.stopPropagation();
                                generateFolderThumbnail(item.path, item.name);
                            };
                        }

                        // Bind Delete action
                        const deleteAction = dropdownMenu.querySelector('.folder-action-delete');
                        if (deleteAction) {
                            deleteAction.onclick = (e) => {
                                e.preventDefault();
                                e.stopPropagation();
                                showDeleteConfirmation(item);
                            };
                        }

                        // Bind Update XML action
                        const updateXmlAction = dropdownMenu.querySelector('.folder-action-update-xml');
                        if (updateXmlAction) {
                            updateXmlAction.onclick = (e) => {
                                e.preventDefault();
                                e.stopPropagation();
                                CLU.openUpdateXmlModal(item.path, item.name);
                            };
                        }

                        // Bind Create/Update series.json action
                        const seriesJsonAction = dropdownMenu.querySelector('.folder-action-series-json');
                        if (seriesJsonAction) {
                            seriesJsonAction.onclick = (e) => {
                                e.preventDefault();
                                e.stopPropagation();
                                CLU.openSeriesJsonModal(item.path, item.name);
                            };
                        }

                        // Bind Add to Pull List action (folders only — a folder is a series)
                        const pullListAction = dropdownMenu.querySelector('.folder-action-pull-list');
                        if (pullListAction) {
                            pullListAction.onclick = (e) => {
                                e.preventDefault();
                                e.stopPropagation();
                                CLU.addFolderToPullList(item.path, item.name);
                            };
                        }
                    }

                    // Bind Choose Custom Cover (both menus: publisher folders are
                    // usually the ones listed at the library root).
                    const customCoverAction = dropdownMenu.querySelector('.folder-action-custom-cover');
                    if (customCoverAction) {
                        customCoverAction.onclick = (e) => {
                            e.preventDefault();
                            e.stopPropagation();
                            openCustomCoverModal(item.path, item.name);
                        };
                    }

                    // Bind Missing File Check action (available for both root and folders with files)
                    const missingAction = dropdownMenu.querySelector('.folder-action-missing');
                    if (missingAction) {
                        missingAction.onclick = (e) => {
                            e.preventDefault();
                            e.stopPropagation();
                            checkMissingFiles(item.path, item.name);
                        };
                    }

                    // Bind Scan Files action (only for root level directories)
                    const scanAction = dropdownMenu.querySelector('.folder-action-scan');
                    if (scanAction) {
                        scanAction.onclick = (e) => {
                            e.preventDefault();
                            e.stopPropagation();
                            scanDirectory(item.path, item.name);
                        };
                    }

                    // Bind Fetch All Metadata action
                    const fetchMetaAction = dropdownMenu.querySelector('.folder-action-fetch-metadata');
                    if (fetchMetaAction) {
                        fetchMetaAction.onclick = (e) => {
                            e.preventDefault();
                            e.stopPropagation();
                            fetchDirMetadataCollection(item.path, item.name);
                        };
                    }

                    // Bind Generate All Missing Thumbnails action (only for root level directories)
                    const genAllThumbsAction = dropdownMenu.querySelector('.folder-action-gen-all-thumbs');
                    if (genAllThumbsAction) {
                        genAllThumbsAction.onclick = (e) => {
                            e.preventDefault();
                            e.stopPropagation();
                            generateAllMissingThumbnails(item.path, item.name);
                        };
                    }

                    // Bind Regenerate All Thumbnails. Destructive, so it goes
                    // through the confirm modal rather than firing on click.
                    const regenAllThumbsAction = dropdownMenu.querySelector('.folder-action-regen-all-thumbs');
                    if (regenAllThumbsAction) {
                        regenAllThumbsAction.onclick = (e) => {
                            e.preventDefault();
                            e.stopPropagation();
                            confirmRegenerateAllThumbnails(item.path, item.name);
                        };
                    }
                }
            }

            // Check if folder has a thumbnail
            if (item.hasThumbnail && item.thumbnailUrl) {
                // Use the folder thumbnail image
                gridItem.classList.add('has-thumbnail');
                img.src = item.thumbnailUrl;
                img.style.display = 'block';
                iconOverlay.style.display = 'none';
            } else {
                // Use the default folder icon
                icon.className = 'bi bi-folder-fill';
                img.style.display = 'none';
            }

            // Handle click for folders
            gridItem.onclick = () => loadDirectory(item.path);

            // Enable drag and drop for folders
            setupFolderDropZone(gridItem, item.path);

        } else {
            gridItem.classList.add('file');
            gridItem.setAttribute('data-path', item.path);
            metaEl.textContent = CLU.formatFileSize(item.size);

            // Add selection checkbox overlay
            const selCheckbox = document.createElement('div');
            selCheckbox.className = 'selection-checkbox';
            selCheckbox.innerHTML = '<i class="bi bi-check-lg"></i>';
            clone.querySelector('.thumbnail-container').appendChild(selCheckbox);

            // Restore selection state (pagination persistence)
            if (selectedFiles.has(item.path)) {
                gridItem.classList.add('bulk-selected');
            }

            // Add has-comic class for comic files
            if (item.hasThumbnail) {
                gridItem.classList.add('has-comic');

                // Show the issue badge for comics.
                //
                // The read icon is a CHILD of this badge, so the badge must not
                // be gated on having an issue number: a filename the parser
                // cannot read would hide the read status as well, which is how
                // "no badge" and "read status not showing" were one bug. Number
                // optional; badge unconditional for a comic.
                const issueBadge = clone.querySelector('.issue-badge');
                if (issueBadge) {
                    const issueNum = badgeIssueNumber(item);
                    const issueNumberSpan = issueBadge.querySelector('.issue-number');
                    if (issueNumberSpan) {
                        issueNumberSpan.textContent = issueNum ? '#' + issueNum : '';
                    }
                    issueBadge.classList.toggle('issue-badge-unnumbered', !issueNum);
                    issueBadge.style.display = 'block';
                }
            }

            // Read state: the badge icon and the two menu labels that depend on
            // it, in one call. Outside the hasThumbnail branch so it is a single
            // unconditional site per file -- a non-comic is never in
            // readIssuesSet, so this leaves its menu at the template defaults.
            applyReadStateToGridItem(gridItem, readIssuesSet.has(item.path));

            // Show missing XML badge if has_comicinfo === 0 (confirmed missing)
            if (item.hasComicinfo === 0) {
                const xmlBadge = clone.querySelector('.xml-badge');
                if (xmlBadge) {
                    xmlBadge.style.display = 'block';
                }
            }

            // Handle actions menu
            if (actionsDropdown) {
                const btn = actionsDropdown.querySelector('button');
                if (btn) {
                    btn.onclick = (e) => {
                        e.stopPropagation();
                        // Bootstrap handles the dropdown toggle automatically
                    };
                }

                // Close dropdown on mouse leave with a small delay
                let leaveTimeout;
                actionsDropdown.onmouseleave = () => {
                    leaveTimeout = setTimeout(() => {
                        if (btn) {
                            const dropdown = bootstrap.Dropdown.getInstance(btn);
                            if (dropdown) {
                                dropdown.hide();
                            }
                        }
                    }, 300); // 300ms delay to allow moving to menu
                };

                // Cancel the close if mouse re-enters
                actionsDropdown.onmouseenter = () => {
                    if (leaveTimeout) {
                        clearTimeout(leaveTimeout);
                    }
                };

                // The "Set Read Date" label and the two read-only menu items are
                // set by applyReadStateToGridItem above, beside the badge icon,
                // so the label and the icon cannot disagree.

                // The pin is a toggle, so the label has to say which way it goes.
                // Only comics have a cover to pin; the server rejects anything
                // else, so don't offer it for the stray .txt/.nfo in a folder.
                const isPinned = pinnedCover === item.path;
                const isComic = /\.(cbz|cbr|zip)$/i.test(item.name);
                const pinAction = actionsDropdown.querySelector('.action-pin-thumb');
                if (pinAction) {
                    pinAction.closest('li').style.display = isComic ? '' : 'none';
                }
                const pinText = actionsDropdown.querySelector('.pin-thumb-text');
                if (pinText) {
                    pinText.textContent = isPinned
                        ? 'Unset Folder Thumbnail'
                        : 'Set as Folder Thumbnail';
                }

                // ComicInfo.xml lives inside a zip, so a CBR cannot be tagged.
                const forceMetaEl = actionsDropdown.querySelector('.action-force-metadata');
                if (forceMetaEl) {
                    forceMetaEl.closest('li').style.display =
                        item.name.toLowerCase().endsWith('.cbr') ? 'none' : '';
                }

                // Bind actions
                const actions = {
                    '.action-pin-thumb': () => toggleFolderPin(item.path, isPinned),
                    '.action-crop': () => executeScript('crop', item.path),
                    '.action-remove-first': () => executeScript('remove', item.path),
                    '.action-edit': () => initEditMode(item.path),
                    '.action-rebuild': () => executeScript('single_file', item.path),
                    '.action-enhance': () => executeScript('enhance_single', item.path),
                    '.action-metadata': () => fetchMetadataCollection(item.path, item.name),
                    '.action-force-metadata': () => forceMetadataCollection(item.path, item.name),
                    '.action-set-read-date': () => openSetReadDateModal(item.path, readIssuesSet.has(item.path)),
                    '.action-mark-unread': () => markIssueAsUnread(item.path),
                    '.action-hide-history': () => hideFromHistory(item.path),
                    '.action-add-to-list': () => openAddToReadingListModal(item.path),
                    '.action-delete': () => showDeleteConfirmation(item)
                };

                Object.entries(actions).forEach(([selector, handler]) => {
                    const el = actionsDropdown.querySelector(selector);
                    if (el) {
                        el.onclick = (e) => {
                            e.preventDefault();
                            e.stopPropagation();
                            handler();
                        };
                    }
                });
            }

            if (item.hasThumbnail) {
                // Set placeholder initially, real source in data-src for lazy loading
                img.src = CLU.staticUrl('images/loading.svg');
                img.dataset.src = item.thumbnailUrl;
                img.dataset.thumbnailPath = item.thumbnailUrl; // loadThumbnail's probe URL
                img.classList.add('lazy');
                img.classList.add('polling'); // not resolved yet; loadThumbnail clears it

                // Handle error loading thumbnail
                img.onerror = function () {
                    this.src = CLU.staticUrl('images/error.svg');
                    this.classList.remove('lazy');
                    this.classList.remove('polling'); // Stop polling on error
                };
            } else {
                // Generic file icon
                gridItem.classList.add('folder'); // Use folder style for icon overlay
                icon.className = 'bi bi-file-earmark-text';
                img.style.display = 'none';

                // Hide info button and actions menu for non-comic files
                const infoButton = clone.querySelector('.info-button');
                if (infoButton) infoButton.style.display = 'none';

                // Hide actions dropdown for .txt files (those actions don't apply)
                if (item.name.toLowerCase().endsWith('.txt')) {
                    const actionsDropdown = clone.querySelector('.item-actions');
                    if (actionsDropdown) actionsDropdown.style.display = 'none';
                }
            }

            // Handle "To Read" button for files (non-root items)
            const toReadButton = clone.querySelector('.to-read-button');
            if (toReadButton) {
                if (!isRootLevel) {
                    toReadButton.style.display = 'flex';
                    // Check if already marked as "to read"
                    if (window.toReadPaths && window.toReadPaths.has(item.path)) {
                        toReadButton.classList.add('marked');
                        const toReadIcon = toReadButton.querySelector('i');
                        if (toReadIcon) toReadIcon.className = 'bi bi-bookmark';
                        toReadButton.title = 'Remove from To Read';
                    }
                    toReadButton.onclick = (e) => {
                        e.stopPropagation();
                        e.preventDefault();
                        toggleToRead(item.path, item.name, item.type, toReadButton);
                    };
                } else {
                    toReadButton.style.display = 'none';
                }
            }

            // Handle click for files - multi-select aware
            gridItem.onclick = (e) => {
                // Skip if clicking interactive elements (buttons, dropdowns, links)
                if (e.target.closest('.no-propagation') || e.target.closest('.item-actions') || e.target.closest('.dropdown-menu')) {
                    return;
                }

                if (isCollectionSelectModeActive()) {
                    e.preventDefault();
                    if (e.shiftKey && lastClickedFileItem) {
                        selectFileRange(gridItem, item.path);
                    } else {
                        toggleFileSelection(gridItem, item.path);
                        lastClickedFileItem = gridItem;
                        lastClickedFilePath = item.path;
                    }
                } else {
                    openFileDefault(item);
                }
            };

            // Add info button event listener for comic files
            if (item.hasThumbnail) {
                const infoButton = gridItem.querySelector('.info-button');
                if (infoButton) {
                    infoButton.onclick = (e) => {
                        e.stopPropagation();
                        e.preventDefault();
                        showCBZInfo(item.path, item.name);
                    };
                }
            }
        }

        fragment.appendChild(clone);
    });

    grid.appendChild(fragment);

    // Initialize lazy loading
    initLazyLoading();

    // Initialize Bootstrap tooltips for truncated names
    initNameTooltips(grid);
}

// ===========================
// Multi-File Selection Functions
// ===========================

/**
 * Open file with default behavior (comic reader or text viewer).
 */
function openFileDefault(item) {
    if (item.hasThumbnail) {
        window._readerAllItems = allItems;
        openComicReader(item.path);
    } else if (item.name.toLowerCase().endsWith('.txt')) {
        openTextFileViewer(item.path, item.name);
    }
}

/**
 * Toggle selection on a single file grid item.
 */
function toggleFileSelection(gridItem, path) {
    if (selectedFiles.has(path)) {
        selectedFiles.delete(path);
        gridItem.classList.remove('bulk-selected');
    } else {
        selectedFiles.add(path);
        gridItem.classList.add('bulk-selected');
    }
    updateCollectionBulkActionBar();
}

/**
 * Select a range of files between lastClickedFileItem and the target item.
 */
function selectFileRange(toGridItem, toPath) {
    const grid = document.getElementById('file-grid');
    const allFileItems = Array.from(grid.querySelectorAll('.grid-item.file'));

    const fromIndex = allFileItems.indexOf(lastClickedFileItem);
    const toIndex = allFileItems.indexOf(toGridItem);

    if (fromIndex === -1 || toIndex === -1) return;

    const start = Math.min(fromIndex, toIndex);
    const end = Math.max(fromIndex, toIndex);

    for (let i = start; i <= end; i++) {
        const el = allFileItems[i];
        const elPath = el.getAttribute('data-path');
        if (elPath) {
            selectedFiles.add(elPath);
            el.classList.add('bulk-selected');
        }
    }

    lastClickedFileItem = toGridItem;
    lastClickedFilePath = toPath;
    updateCollectionBulkActionBar();
}

/**
 * Clear all file selections.
 */
function clearFileSelection() {
    selectedFiles.clear();
    lastClickedFileItem = null;
    lastClickedFilePath = null;
    document.querySelectorAll('.grid-item.file.bulk-selected').forEach(el => {
        el.classList.remove('bulk-selected');
    });
    updateCollectionBulkActionBar();
}

/**
 * Update the bulk action bar visibility and count.
 * Visibility tracks Multi-Select mode (not selection size), matching reading_list.js.
 */
function updateCollectionBulkActionBar() {
    const bar = document.getElementById('collectionBulkActionBar');
    const countEl = document.getElementById('collectionBulkCount');
    const grid = document.getElementById('file-grid');

    if (!bar) return;

    if (isCollectionSelectModeActive()) {
        bar.style.display = '';
        if (countEl) countEl.textContent = `${selectedFiles.size} file${selectedFiles.size === 1 ? '' : 's'} selected`;
        if (grid) grid.classList.add('selection-active');
        syncBulkBarHeight(bar);
    } else {
        bar.style.display = 'none';
        if (grid) grid.classList.remove('selection-active');
        document.body.style.removeProperty('--clu-bulkbar-h');
    }
}

/**
 * Publish the fixed bulk action bar's height so the sticky pager sits above it and the
 * page reserves space for it. Measured rather than hardcoded because the bar's buttons
 * wrap onto extra rows at narrow widths.
 * @param {HTMLElement} bar - The bulk action bar element.
 */
let _bulkBarResizeObserver = null;
function syncBulkBarHeight(bar) {
    const apply = () => document.body.style.setProperty('--clu-bulkbar-h', bar.offsetHeight + 'px');
    // After the slide-up animation has laid the bar out
    requestAnimationFrame(apply);
    if (!_bulkBarResizeObserver && 'ResizeObserver' in window) {
        _bulkBarResizeObserver = new ResizeObserver(apply);
        _bulkBarResizeObserver.observe(bar);
    }
}

/**
 * Multi-Select mode toggle (touch-friendly entry point).
 */
function isCollectionSelectModeActive() {
    return document.body.classList.contains('collection-select-mode');
}

function toggleCollectionSelectMode() {
    const enabling = !isCollectionSelectModeActive();
    document.body.classList.toggle('collection-select-mode', enabling);

    const toggleBtn = document.getElementById('toggleCollectionSelectModeBtn');
    if (toggleBtn) {
        toggleBtn.classList.toggle('active', enabling);
        toggleBtn.setAttribute('aria-pressed', String(enabling));
    }

    const hint = document.getElementById('selectionHint');
    if (hint) hint.style.display = enabling ? '' : 'none';

    if (!enabling) {
        // Exiting: drop selection state
        selectedFiles.clear();
        lastClickedFileItem = null;
        lastClickedFilePath = null;
        document.querySelectorAll('.grid-item.file.bulk-selected').forEach(el => {
            el.classList.remove('bulk-selected');
        });
    }

    updateCollectionBulkActionBar();
}

/**
 * Extract series name from filename (adapted from files_context_menu.js).
 */
function extractCollectionSeriesName(filename) {
    let name = filename.replace(/\.(cbz|cbr|pdf)$/i, '');
    name = name.replace(/\s+#?\d+\s*\(\d{4}\).*$/i, '');
    name = name.replace(/\s+#?\d+.*$/i, '');
    name = name.replace(/\s+v\d+.*$/i, '');
    name = name.replace(/\s+\(\d{4}\).*$/i, '');
    return name.trim();
}

/**
 * Get the most common series name from a list of file paths.
 */
function getCollectionMostCommonSeriesName(filePaths) {
    const seriesCount = {};
    filePaths.forEach(path => {
        const filename = path.split('/').pop();
        const seriesName = extractCollectionSeriesName(filename);
        if (seriesName) {
            seriesCount[seriesName] = (seriesCount[seriesName] || 0) + 1;
        }
    });

    let maxCount = 0;
    let mostCommon = null;
    const uniqueSeriesCount = Object.keys(seriesCount).length;

    for (const [series, count] of Object.entries(seriesCount)) {
        if (count > maxCount) {
            maxCount = count;
            mostCommon = series;
        }
    }

    return {
        seriesName: mostCommon,
        hasMultipleSeries: uniqueSeriesCount > 1,
        uniqueSeriesCount
    };
}

/**
 * Bulk action: Create a folder and move selected files into it.
 */
function bulkCreateFolder() {
    if (selectedFiles.size === 0) return;

    const filePaths = Array.from(selectedFiles);
    const seriesInfo = getCollectionMostCommonSeriesName(filePaths);

    // Populate folder name modal
    const nameInput = document.getElementById('collectionFolderName');
    const messageEl = document.getElementById('collectionFolderPromptMessage');
    const fileList = document.getElementById('collectionFolderFileList');

    nameInput.value = seriesInfo.seriesName || '';
    if (seriesInfo.hasMultipleSeries) {
        messageEl.textContent = `Selected files contain ${seriesInfo.uniqueSeriesCount} different series. Please enter a folder name:`;
    } else {
        messageEl.textContent = 'Enter a name for the new folder:';
    }

    fileList.innerHTML = '';
    filePaths.forEach(p => {
        const li = document.createElement('li');
        li.className = 'list-group-item';
        li.textContent = p.split('/').pop();
        fileList.appendChild(li);
    });

    const modal = new bootstrap.Modal(document.getElementById('collectionFolderNameModal'));
    modal.show();

    // Handle Enter key
    nameInput.onkeypress = (e) => {
        if (e.key === 'Enter') document.getElementById('collectionConfirmFolderBtn').click();
    };

    // Focus input when modal opens
    document.getElementById('collectionFolderNameModal').addEventListener('shown.bs.modal', () => {
        nameInput.focus();
    }, { once: true });
}

/**
 * Bulk action: Combine selected CBZ files.
 */
function bulkCombineFiles() {
    const cbzFiles = Array.from(selectedFiles).filter(f => f.toLowerCase().endsWith('.cbz'));

    if (cbzFiles.length < 2) {
        CLU.showError('Please select at least 2 CBZ files to combine.');
        return;
    }

    const firstName = cbzFiles[0].split('/').pop();
    const suggestedName = extractCollectionSeriesName(firstName) || 'Combined';
    document.getElementById('collectionCombineName').value = suggestedName;

    const fileListEl = document.getElementById('collectionCombineFileList');
    fileListEl.innerHTML = '<strong>Files to combine:</strong><br>' +
        cbzFiles.map(f => `&bull; ${f.split('/').pop()}`).join('<br>');

    const modal = new bootstrap.Modal(document.getElementById('collectionCombineModal'));
    modal.show();
}

/**
 * Bulk action: Delete selected files – contract setup for clu-delete.js
 */
function bulkDeleteFiles() {
    if (selectedFiles.size === 0) return;
    window._cluDelete = {
        onBulkDeleteComplete: function (paths, results) {
            const successes = results.filter(r => r.success);
            const failures = results.filter(r => !r.success);
            if (successes.length > 0) CLU.showSuccess('Deleted ' + successes.length + ' file(s)');
            if (failures.length > 0) CLU.showError(failures.length + ' file(s) failed to delete');
            clearFileSelection();
            refreshCurrentView(true, true);
        }
    };
    CLU.showBulkDeleteConfirmation(Array.from(selectedFiles));
}

/**
 * Bulk action: Fetch metadata for the selected files. Delegates to
 * BulkMetadataReview, which posts /api/bulk-metadata/start, polls progress,
 * and opens the review modal at end of job.
 */
function bulkFetchMetadata() {
    if (selectedFiles.size === 0) return;
    const filePaths = Array.from(selectedFiles).filter(f => /\.cbz$|\.zip$/i.test(f));
    if (filePaths.length === 0) {
        CLU.showError('No CBZ files selected');
        return;
    }
    if (typeof BulkMetadataReview === 'undefined' || !BulkMetadataReview.startJob) {
        CLU.showError('Bulk metadata UI failed to load.');
        return;
    }
    BulkMetadataReview.startJob({
        scope: 'files',
        paths: filePaths,
        onDone: function () {
            clearFileSelection();
            refreshCurrentView(true, true);
        }
    });
}

/**
 * Bulk action: Remove ComicInfo.xml from selected CBZ files.
 */
function bulkRemoveXml() {
    if (selectedFiles.size === 0) return;

    const cbzFiles = Array.from(selectedFiles).filter(f => f.toLowerCase().endsWith('.cbz'));

    if (cbzFiles.length === 0) {
        CLU.showError('No CBZ files selected');
        return;
    }

    document.getElementById('collectionRemoveXmlCount').textContent = cbzFiles.length;

    const fileList = document.getElementById('collectionRemoveXmlFileList');
    fileList.innerHTML = '';
    cbzFiles.forEach(p => {
        const li = document.createElement('li');
        li.className = 'list-group-item';
        li.textContent = p.split('/').pop();
        fileList.appendChild(li);
    });

    const modal = new bootstrap.Modal(document.getElementById('collectionRemoveXmlModal'));
    modal.show();
}

/**
 * After a successful combine, prompt user to delete the original source files.
 * Re-uses the existing delete-multiple modal and endpoint.
 */
function promptDeleteOriginalFiles(filePaths, outputPath, desiredFilename) {
    // Clear the bulk selection first (the combine is done)
    clearFileSelection();

    // Populate the delete modal with the original files (uses unified IDs from modal_delete_confirm.html)
    document.getElementById('deleteMultipleCount').textContent = filePaths.length;

    const fileList = document.getElementById('deleteMultipleFileList');
    fileList.innerHTML = '';
    filePaths.forEach(p => {
        const li = document.createElement('li');
        li.className = 'list-group-item';
        li.textContent = p.split('/').pop();
        fileList.appendChild(li);
    });

    // Temporarily override the confirm button to delete these specific files
    const deleteBtn = document.getElementById('confirmDeleteMultipleBtn');
    const modalEl = document.getElementById('deleteMultipleModal');
    const modalTitle = modalEl.querySelector('.modal-title');
    const originalTitle = modalTitle.textContent;
    modalTitle.textContent = 'Delete Original Files?';

    // Store the one-time handler so we can remove it
    function onConfirmDelete() {
        const modal = bootstrap.Modal.getInstance(modalEl);
        if (modal) modal.hide();

        fetch('/api/delete-multiple', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ targets: filePaths })
        })
        .then(r => r.json())
        .then(data => {
            if (!data.results) {
                CLU.showError('Unexpected response from server');
                return;
            }
            const successes = data.results.filter(r => r.success);
            const failures = data.results.filter(r => !r.success);
            if (successes.length > 0) CLU.showSuccess(`Deleted ${successes.length} original file(s)`);
            if (failures.length > 0) CLU.showError(`${failures.length} file(s) failed to delete`);

            // If output file has a conflict suffix (e.g. "(1)"), rename to the desired name now that originals are gone
            if (outputPath && desiredFilename) {
                const actualFilename = outputPath.split('/').pop();
                if (actualFilename !== desiredFilename) {
                    const desiredPath = outputPath.substring(0, outputPath.lastIndexOf('/') + 1) + desiredFilename;
                    fetch('/move', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ source: outputPath, destination: desiredPath })
                    })
                    .then(r => r.json())
                    .then(moveResult => {
                        if (moveResult.success) {
                            CLU.showSuccess(`Renamed to ${desiredFilename}`);
                        }
                        refreshCurrentView(true, true);
                    })
                    .catch(() => {
                        refreshCurrentView(true, true);
                    });
                    return;
                }
            }
            refreshCurrentView(true, true);
        })
        .catch(err => {
            CLU.showError('Error deleting files: ' + err.message);
        });
    }

    // One-time click handler
    deleteBtn.addEventListener('click', onConfirmDelete, { once: true });

    // Restore title when modal is hidden (whether confirmed or cancelled)
    modalEl.addEventListener('hidden.bs.modal', function restore() {
        modalTitle.textContent = originalTitle;
        deleteBtn.removeEventListener('click', onConfirmDelete);
        modalEl.removeEventListener('hidden.bs.modal', restore);
    });

    const modal = new bootstrap.Modal(modalEl);
    modal.show();
}

// Wire up modal confirm buttons on DOMContentLoaded
document.addEventListener('DOMContentLoaded', () => {
    // Folder creation confirm
    const folderBtn = document.getElementById('collectionConfirmFolderBtn');
    if (folderBtn) {
        folderBtn.addEventListener('click', () => {
            const folderName = document.getElementById('collectionFolderName').value.trim();
            if (!folderName) {
                CLU.showError('Please enter a folder name.');
                return;
            }

            const modal = bootstrap.Modal.getInstance(document.getElementById('collectionFolderNameModal'));
            if (modal) modal.hide();

            const filePaths = Array.from(selectedFiles);
            const firstFilePath = filePaths[0];
            const parentDir = firstFilePath.substring(0, firstFilePath.lastIndexOf('/'));
            const newFolderPath = `${parentDir}/${folderName}`;

            fetch('/create-folder', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ path: newFolderPath })
            })
            .then(r => r.json())
            .then(result => {
                if (result.success || (result.error && result.error.includes('exists'))) {
                    // One batch request: one server op, not one thread per file.
                    return fetch('/move-batch', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            items: filePaths.map(filePath => ({
                                source: filePath,
                                destination: `${newFolderPath}/${filePath.split('/').pop()}`
                            }))
                        })
                    }).then(r => r.json());
                } else {
                    throw new Error(result.error || 'Failed to create folder');
                }
            })
            .then(moveResult => {
                if (!moveResult || !moveResult.success) {
                    throw new Error((moveResult && moveResult.error) || 'Move failed');
                }
                CLU.showSuccess(`Moved ${filePaths.length} file(s) to "${folderName}"`);
                clearFileSelection();
                refreshCurrentView(true, true);
            })
            .catch(err => {
                CLU.showError('Error creating folder: ' + err.message);
            });
        });
    }

    // Combine confirm
    const combineBtn = document.getElementById('collectionConfirmCombineBtn');
    if (combineBtn) {
        combineBtn.addEventListener('click', () => {
            const fileName = document.getElementById('collectionCombineName').value.trim();
            if (!fileName) {
                CLU.showError('Please enter a filename.');
                return;
            }

            const cbzFiles = Array.from(selectedFiles).filter(f => f.toLowerCase().endsWith('.cbz'));
            if (cbzFiles.length < 2) {
                CLU.showError('Need at least 2 CBZ files.');
                return;
            }

            const modal = bootstrap.Modal.getInstance(document.getElementById('collectionCombineModal'));
            if (modal) modal.hide();

            const firstFile = cbzFiles[0];
            const lastSlash = Math.max(firstFile.lastIndexOf('/'), firstFile.lastIndexOf('\\'));
            const directory = firstFile.substring(0, lastSlash);

            CLU.showSuccess('Combining files...');

            fetch('/api/combine-cbz', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    files: cbzFiles,
                    output_name: fileName,
                    directory: directory
                })
            })
            .then(r => {
                if (!r.ok) return r.text().then(t => { throw new Error(`Server error ${r.status}: ${t}`); });
                return r.json();
            })
            .then(data => {
                if (data.success) {
                    CLU.showSuccess(`Created ${data.output_file}`);
                    refreshCurrentView(true, true);

                    // Ask user if they want to delete the original files
                    // Pass output info so we can rename to the desired name after deleting originals
                    promptDeleteOriginalFiles(cbzFiles, data.output_path, fileName + '.cbz');
                } else {
                    CLU.showError(data.error || 'Failed to combine files');
                }
            })
            .catch(err => {
                CLU.showError(err.message || 'Error combining files');
            });
        });
    }

    // Bulk delete confirm handled by clu-delete.js

    // Remove XML confirm button
    const collectionConfirmRemoveXmlBtn = document.getElementById('collectionConfirmRemoveXmlBtn');
    if (collectionConfirmRemoveXmlBtn) {
        collectionConfirmRemoveXmlBtn.addEventListener('click', () => {
            const cbzFiles = Array.from(selectedFiles).filter(f => f.toLowerCase().endsWith('.cbz'));

            const modalEl = document.getElementById('collectionRemoveXmlModal');
            const modal = bootstrap.Modal.getInstance(modalEl);
            if (modal) modal.hide();

            fetch('/cbz-bulk-clear-comicinfo', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ paths: cbzFiles })
            })
            .then(r => r.json())
            .then(data => {
                if (data.success) {
                    CLU.showSuccess(data.queued
                        ? `Remove XML for ${data.total} file(s) is queued and will start when the current job finishes.`
                        : `Removing XML from ${data.total} file(s)...`);
                    clearFileSelection();
                } else {
                    CLU.showError(data.error || 'Failed to remove XML');
                }
            })
            .catch(err => {
                CLU.showError('Error removing XML: ' + err.message);
            });
        });
    }

    // Escape key to clear selection
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && selectedFiles.size > 0 && !document.querySelector('.modal.show')) {
            clearFileSelection();
        }
    });
});


/**
 * Render pagination controls.
 * @param {number} totalItems - Total number of items (after filtering)
 */
function renderPagination(totalItems) {
    const paginationNav = document.getElementById('pagination-controls');
    const paginationList = document.getElementById('pagination-list');
    const readout = document.getElementById('pagination-readout');
    if (!paginationNav || !paginationList) return;

    // Use totalItems parameter, or default to allItems.length for backward compatibility
    const itemCount = totalItems !== undefined ? totalItems : allItems.length;

    if (itemCount <= itemsPerPage) {
        paginationNav.style.display = 'none';
        // Leave .is-floating alone: the observer only fires when the sentinel's
        // intersection actually changes, so clearing it here can leave a pinned bar
        // without its chrome the next time the pager is shown at the same scroll spot.
        return;
    }

    paginationNav.style.display = 'block';

    const totalPages = Math.max(1, Math.ceil(itemCount / itemsPerPage));

    // The shared bar keeps keyboard focus across the rebuild.
    CLU.renderPageLinks(paginationList, currentPage, totalPages, changePage);

    // The toolbar's count (#collectionCount) says "Showing 1–24 of 79 items";
    // the sticky bar only says where you are, so the two do not repeat.
    if (readout) {
        readout.textContent = `Page ${CLU.formatCount(currentPage)} of ${CLU.formatCount(totalPages)}`;
    }

    syncPageJumpSelect(totalPages);
}

/**
 * Jump the viewport back to the first row of the grid.
 * Instant rather than smooth: the pager is always reachable now, so there is nothing to
 * chase, and animating past 250 tiles fights the lazy-load observer.
 */
function scrollGridToTop() {
    const grid = document.getElementById('file-grid');
    if (grid) grid.scrollIntoView({ behavior: 'auto', block: 'start' });
}

/**
 * Jump the viewport back to the very top of the page (pager "Back to top" button).
 * Unlike scrollGridToTop() this clears the folder header and breadcrumb too, and it
 * animates: this one is a deliberate user action, not a side effect of paging, so the
 * movement is what tells them the page didn't reload. Honours reduced-motion.
 */
function scrollPageToTop() {
    const reduce = window.matchMedia
        && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    window.scrollTo({ top: 0, behavior: reduce ? 'auto' : 'smooth' });
}

/**
 * Change the current page.
 * @param {number} page - The page number to switch to.
 */
function changePage(page) {
    page = parseInt(page, 10);
    if (Number.isNaN(page)) return;

    if (isAllBooksMode) {
        const totalPages = Math.max(1, Math.ceil((allBooksTotal || 0) / itemsPerPage));
        if (page < 1 || page > totalPages) return;
        currentPage = page;
        // Soft load: keep the grid mounted so the sticky pager holds its position
        fetchAllBooksPage({ soft: true });
        scrollGridToTop();
        return;
    }

    const filteredItems = getFilteredItems();
    const totalPages = Math.ceil(filteredItems.length / itemsPerPage);
    if (page < 1 || page > totalPages) return;

    currentPage = page;
    renderPage();
    loadVisiblePageData();
    syncNavUrl();

    scrollGridToTop();
}

/**
 * Jump to a specific page.
 * @param {string|number} page - The page number to jump to.
 */
function jumpToPage(page) {
    changePage(parseInt(page));
}

/**
 * Fill the sticky pager's "Jump to" select with one option per page and select the
 * current one. Offering only real pages is what keeps an out-of-range jump impossible.
 *
 * The options are rebuilt only when the page count actually changes: renderPagination()
 * runs on every page click, and a 250-page library would otherwise churn 250 nodes each
 * time for a list that has not moved.
 * @param {number} totalPages - The number of pages currently available.
 */
function syncPageJumpSelect(totalPages) {
    const select = document.getElementById('pageJumpSelect');
    if (!select) return;

    if (select.dataset.totalPages !== String(totalPages)) {
        const options = document.createDocumentFragment();
        for (let p = 1; p <= totalPages; p++) {
            const opt = document.createElement('option');
            opt.value = String(p);
            opt.textContent = `${p} of ${totalPages}`;
            options.appendChild(opt);
        }
        select.innerHTML = '';
        select.appendChild(options);
        select.dataset.totalPages = String(totalPages);
    }

    select.value = String(currentPage);
}

/**
 * Change items per page.
 * @param {number} value - The number of items per page.
 */
function changeItemsPerPage(value) {
    itemsPerPage = parseInt(value);
    try {
        localStorage.setItem('collectionItemsPerPage', String(itemsPerPage));
    } catch (e) {
        // Ignore storage errors (e.g. private mode / quota)
    }
    syncItemsPerPageSelects(String(value));
    currentPage = 1;
    if (isAllBooksMode) {
        fetchAllBooksPage();
        return;
    }
    renderPage();
    loadVisiblePageData();
    syncNavUrl();
}

/**
 * Restore the saved items-per-page preference from localStorage and sync the
 * <select> control so the choice persists across navigation and reloads.
 */
function restoreItemsPerPage() {
    let saved;
    try {
        saved = localStorage.getItem('collectionItemsPerPage');
    } catch (e) {
        return;
    }
    if (!saved) return;

    // A size saved under the old set (21/49/98/252) moves to the nearest
    // option instead of being dropped, and the snapped value is saved back.
    const snapped = CLU.snapPerPage(saved, document.getElementById('itemsPerPage'));
    if (snapped === null) return;
    itemsPerPage = snapped;
    syncItemsPerPageSelects(String(snapped));
    if (String(snapped) !== saved) {
        try {
            localStorage.setItem('collectionItemsPerPage', String(snapped));
        } catch (e) {
            // Ignore storage errors (e.g. private mode / quota)
        }
    }
}

// Grid layouts. The value is the class appended to #file-grid ('' = the
// stylesheet default), and doubles as the allowlist for the saved preference.
// 'text' is not a separate renderer: it restyles the same .grid-item nodes as
// rows, so everything renderGrid wires up (read state, selection, menus,
// progressive folder counts) holds in every layout.
const CARD_SIZES = { standard: '', large: 'cards-lg', text: 'view-text' };
const CARD_SIZE_STORAGE_KEY = 'collectionCardSize';

/**
 * Switch the grid between card sizes and remember the choice.
 *
 * Purely presentational -- the page contents and pagination are unchanged, so
 * this only swaps a class rather than re-rendering.
 * @param {string} size - A key of CARD_SIZES.
 */
function changeCardSize(size) {
    if (!Object.prototype.hasOwnProperty.call(CARD_SIZES, size)) return;

    applyCardSize(size);
    try {
        localStorage.setItem(CARD_SIZE_STORAGE_KEY, size);
    } catch (e) {
        // Ignore storage errors (e.g. private mode / quota)
    }
}

/**
 * Put the grid into a card size and reflect it on the toggle buttons.
 * @param {string} size - A key of CARD_SIZES.
 */
function applyCardSize(size) {
    const grid = document.getElementById('file-grid');
    if (grid) {
        // The class lives on the container, which survives the innerHTML
        // rewrites in renderGrid() -- so this holds across page changes.
        Object.values(CARD_SIZES).forEach(cls => {
            if (cls) grid.classList.remove(cls);
        });
        if (CARD_SIZES[size]) grid.classList.add(CARD_SIZES[size]);
        // Name widths change with the layout, so which names are truncated
        // (and so need a tooltip) does too.
        initNameTooltips(grid);
    }

    const buttons = {
        standard: document.getElementById('cardSizeStandardBtn'),
        large: document.getElementById('cardSizeLargeBtn'),
        text: document.getElementById('cardSizeTextBtn'),
    };
    Object.entries(buttons).forEach(([key, btn]) => {
        if (!btn) return;
        const active = key === size;
        btn.classList.toggle('active', active);
        btn.setAttribute('aria-pressed', String(active));
    });
}

/**
 * Restore the saved card size from localStorage so the choice survives
 * navigation and reloads, the same way the per-page preference does.
 */
function restoreCardSize() {
    let saved;
    try {
        saved = localStorage.getItem(CARD_SIZE_STORAGE_KEY);
    } catch (e) {
        saved = null;
    }
    // Anything unrecognised (including a value from an older build) falls back
    // to the stylesheet default rather than leaving the toggle out of step.
    applyCardSize(Object.prototype.hasOwnProperty.call(CARD_SIZES, saved) ? saved : 'standard');
}

/**
 * Point the filter-bar per-page select at a value.
 *
 * #itemsPerPage is the single source of truth for the allowed values --
 * restoreItemsPerPage() snaps the saved preference to its options.
 * @param {string} value - The option value to select.
 */
function syncItemsPerPageSelects(value) {
    const el = document.getElementById('itemsPerPage');
    if (el && el.value !== value) el.value = value;
}

/**
 * Toggle a cosmetic "detached" class while the sticky pager is pinned to the viewport.
 * Positioning is pure CSS — this only drives the pill background and shadow, so losing
 * IntersectionObserver costs nothing but the resting-state polish.
 */
function initPaginationStickyObserver() {
    const sentinel = document.getElementById('pagination-sentinel');
    const nav = document.getElementById('pagination-controls');
    if (!nav) return;

    if (!sentinel || !('IntersectionObserver' in window)) {
        nav.classList.add('is-floating');
        return;
    }

    new IntersectionObserver(([entry]) => {
        nav.classList.toggle('is-floating', !entry.isIntersecting);
    }, { threshold: 0 }).observe(sentinel);
}

/**
 * Soft loading state for in-place page changes: keeps the grid mounted so the sticky
 * pager holds its position instead of vanishing and re-appearing on every click.
 * @param {boolean} busy
 */
function setPageBusy(busy) {
    const grid = document.getElementById('file-grid');
    const nav = document.getElementById('pagination-controls');
    if (grid) grid.classList.toggle('grid-busy', busy);
    if (!nav) return;
    nav.classList.toggle('is-busy', busy);
    nav.setAttribute('aria-busy', busy ? 'true' : 'false');
}

/**
 * Update the filter bar with available letters based on current items.
 */
function updateFilterBar() {
    const filterContainer = document.getElementById('gridFilterButtons');
    if (!filterContainer) return;

    const btnGroup = filterContainer.querySelector('.btn-group');
    if (!btnGroup) return;

    // In All Books the letters come from the server (the full filtered
    // universe, not just this page); otherwise from the folder's names.
    // CLU.sortLetters files anything that is not A-Z under '#'.
    const letters = isAllBooksMode
        ? (allBooksLetters || [])
        : allItems.map(item => item.name.charAt(0).toUpperCase());

    CLU.letterBar(btnGroup, {
        letters,
        active: currentFilter === 'all' ? '' : currentFilter,
        onChange: filterItems,
    });

    // Show the filter bar if we have items
    const totalItems = isAllBooksMode ? (allBooksTotal || 0) : allItems.length;
    filterContainer.hidden = !(totalItems > 0 || letters.length > 0);

    // --- SEARCH BOX LOGIC (show if >25 items) ---
    const searchRow = document.getElementById('gridSearchRow');
    if (searchRow) {
        // Check if search input already exists
        let existingInput = document.getElementById('gridSearch');
        // Folder views filter rows already here, at once; All Books asks the
        // server, after a pause. A box bound for the other mode is rebuilt.
        const mode = isAllBooksMode ? 'server' : 'local';

        // A search in progress keeps its box even when it narrows the list
        // below 25, or the user could not edit or clear it.
        if (totalItems > 25 || gridSearchRaw.trim()) {
            // A box out of step with the state (a folder change cleared the
            // search, or Back restored one) is rebuilt too, so its binding
            // starts from the new value -- unless the user is typing in it,
            // when the state is the one lagging (All Books waits 250ms).
            const stale = existingInput && document.activeElement !== existingInput
                && existingInput.value.trim() !== gridSearchRaw.trim();
            if (!existingInput || existingInput.dataset.searchMode !== mode || stale) {
                searchRow.innerHTML = '';
                searchRow.appendChild(CLU.searchInput({
                    id: 'gridSearch', label: gridSearchLabel(), value: gridSearchRaw,
                }));
                existingInput = document.getElementById('gridSearch');
                existingInput.dataset.searchMode = mode;
                CLU.bindSearch(existingInput, onGridSearch, { delay: isAllBooksMode ? 250 : 0 });
            } else if (existingInput.getAttribute('aria-label') !== gridSearchLabel()) {
                CLU.setSearchLabel(existingInput, gridSearchLabel());
            }
        } else {
            // Remove input if items <= 25
            if (existingInput) {
                searchRow.innerHTML = '';
            }
        }
    }
}

/**
 * Filter items based on the selected letter (the letter bar's onChange; it
 * marks its own buttons and sends a second click on a letter back to '').
 * @param {string} letter - '' or 'all' for All, '#', or A-Z
 */
function filterItems(letter) {
    currentFilter = letter && letter !== 'all' ? letter : 'all';

    // Reset to first page and re-render
    currentPage = 1;
    if (isAllBooksMode) {
        fetchAllBooksPage();
        return;
    }
    renderPage();
    loadVisiblePageData();
    syncNavUrl();
}

// Covers refreshed in this page view (thumbnail URLs). The document's image
// cache can still hold the old bytes under the same URL for max-age, so any
// later card for one of these keeps fetching with cache: 'reload'.
const _refreshedCovers = new Set();

/** 5xx answers a cover may get before it is shown as an error (~1 min at 5s). */
const THUMBNAIL_5XX_RETRIES = 12;

/** True when a fetch was redirected to /static/images/<name>. */
function _redirectedTo(response, name) {
    if (!response.redirected) return false;
    try {
        return new URL(response.url).pathname.endsWith('/images/' + name);
    } catch (e) {
        return false;
    }
}

/**
 * Load a cover with one cacheable request, polling only while it is generated.
 *
 * The probe *is* the load: a plain fetch of /api/thumbnail, which the server
 * answers with the cover (private, max-age=300), a redirect to loading.svg
 * (still generating: ask again in 2s) or a redirect to error.svg (terminal for
 * this page view: stop). An <img> cannot see whether its request was
 * redirected, which is why this goes through fetch. Never add a timestamp to
 * the URL: the cover would then never come from the HTTP cache.
 *
 * A reload supersedes a probe already in flight: each call takes a generation
 * number, and a continuation from an older generation does nothing.
 * @param {HTMLImageElement} img - Image with data-thumbnail-path and class 'polling'
 * @param {{reload?: boolean}} [opts] - reload: bypass and overwrite the HTTP cache
 */
function loadThumbnail(img, opts) {
    // CLU.url: the same URL is fetched and then set as img.src, so it has to
    // carry a path prefix before either (see clu-url.js).
    const url = CLU.url(img.dataset.thumbnailPath);
    if (!url || !img.classList.contains('polling')) return;
    const reload = !!(opts && opts.reload) || _refreshedCovers.has(url);
    // one in-flight probe per image, unless this one is a reload
    if (img.dataset.isPolling === 'true' && !(opts && opts.reload)) return;
    if (opts && opts.reload) _refreshedCovers.add(url);
    const gen = String((parseInt(img.dataset.loadGen || '0', 10) || 0) + 1);
    img.dataset.loadGen = gen;
    img.dataset.isPolling = 'true';
    const current = () => img.dataset.loadGen === gen;
    const retry = (delay) => {
        img.dataset.isPolling = 'false';
        // a card removed by a re-render stops here; its replacement probes itself
        if (img.isConnected && img.classList.contains('polling')) {
            setTimeout(() => loadThumbnail(img, opts), delay);
        }
    };

    fetch(url, { credentials: 'same-origin', cache: reload ? 'reload' : 'default' })
        .then(response => {
            if (!current()) return;
            if (_redirectedTo(response, 'loading.svg')) {
                // Still generating
                retry(2000);
                return;
            }
            if (response.status >= 500
                    && (parseInt(img.dataset.serverErrors || '0', 10) || 0) < THUMBNAIL_5XX_RETRIES) {
                // Transient: "database is locked", or a proxy 502/503 while the
                // worker restarts. Retry like a network error, but not forever.
                img.dataset.serverErrors = String((parseInt(img.dataset.serverErrors || '0', 10) || 0) + 1);
                retry(5000);
                return;
            }
            if (!response.ok || _redirectedTo(response, 'error.svg')) {
                // Terminal for this page view (a 4xx such as a 403, error.svg,
                // or a 5xx that outlasted its retries)
                img.dataset.isPolling = 'false';
                img.classList.remove('polling', 'lazy');
                img.src = CLU.staticUrl('images/error.svg');
                return;
            }
            img.dataset.serverErrors = '0';
            // Drain the body so the HTTP cache entry is complete
            return response.blob().then(blob => {
                if (!current()) return;
                img.dataset.isPolling = 'false';
                img.classList.remove('polling');
                if (reload) {
                    // The old cover may sit in the document's image cache under
                    // the same URL, so show the bytes we just fetched.
                    const objectUrl = URL.createObjectURL(blob);
                    img.addEventListener('load', () => URL.revokeObjectURL(objectUrl), { once: true });
                    img.addEventListener('error', () => URL.revokeObjectURL(objectUrl), { once: true });
                    img.src = objectUrl;
                } else {
                    img.src = url; // served from the HTTP cache
                }
            });
        })
        .catch(() => {
            if (current()) retry(5000);
        });
}

/**
 * Wire up cover loading for dashboard swiper cards.
 *
 * Swiper cards are rendered via innerHTML strings, so (unlike the main grid)
 * they don't get the polling behaviour automatically. Without it, a newly added
 * issue whose thumbnail hasn't been generated yet shows the "Loading..."
 * placeholder forever, because /api/thumbnail redirects to loading.svg and
 * nothing re-checks until a full page refresh.
 *
 * Each target img is rendered with src=loading.svg and data-thumbnail holding
 * the real /api/thumbnail URL; this loads it the same way as the grid.
 * @param {HTMLElement} container - Element containing img.thumbnail[data-thumbnail] nodes
 */
function initSwiperThumbnails(container) {
    if (!container) return;
    container.querySelectorAll('img.thumbnail[data-thumbnail]').forEach(img => {
        const thumbnailUrl = img.dataset.thumbnail;
        if (!thumbnailUrl || img.dataset.thumbnailPath) return; // skip if already wired
        img.dataset.thumbnailPath = thumbnailUrl;
        img.classList.add('polling');

        img.onerror = function () {
            this.src = CLU.staticUrl('images/error.svg');
            this.classList.remove('polling');
        };
        loadThumbnail(img);
    });
}

/**
 * Set the page header title (the h1 rendered by partials/page_header.html).
 * Only the text span changes, so the icon stays.
 * @param {string} text - The current folder or view name.
 */
function setCollectionTitle(text) {
    const title = document.getElementById('collectionTitle');
    if (!title) return;
    const span = title.querySelector('.clu-page-title-text');
    if (span) span.textContent = text;
    title.title = text;
}

/**
 * Update breadcrumb with a simple title (for special views like Recently Added)
 * @param {string} title - The title to display
 */
function updateBreadcrumb(title) {
    setCollectionTitle(title);
    const breadcrumb = document.getElementById('breadcrumb');
    breadcrumb.innerHTML = '';

    const li = document.createElement('li');
    li.className = 'breadcrumb-item active';
    li.textContent = title;
    breadcrumb.appendChild(li);
}

/**
 * Update the breadcrumb navigation.
 * @param {string} path - The current directory path.
 */
function renderBreadcrumbs(path) {
    const breadcrumb = document.getElementById('breadcrumb');
    breadcrumb.innerHTML = '';

    // Title: the current folder; at a library root, that library's name
    // (window.libraryData is set by the selector when there are several).
    const pathSegments = (path || '').split(/[/\\]/).filter(Boolean);
    let pageTitle = pathSegments.length ? pathSegments[pathSegments.length - 1] : 'Home';
    if (!path || currentIsLibraryRoot) {
        // window.libraryData is only filled when there are several libraries;
        // otherwise the folder name keeps the title matching the breadcrumb's
        // last item instead of saying "Home" under "Home / data".
        const lib = (window.libraryData || []).find(l => l.path === path);
        pageTitle = lib ? lib.name : (pathSegments[pathSegments.length - 1] || 'Home');
    }
    setCollectionTitle(pageTitle);

    // Always add Home/Root
    const homeLi = document.createElement('li');
    homeLi.className = 'breadcrumb-item';
    
    const icon0 = document.createElement('i');
    icon0.className = 'bi bi-hdd-network me-1 text-primary';

    if (!path) {
        homeLi.classList.add('active', 'fw-medium');
        homeLi.appendChild(icon0);
        homeLi.appendChild(document.createTextNode('Home'));
    } else {
        const homeLink = document.createElement('a');
        homeLink.href = '#';
        homeLink.className = 'text-decoration-none fw-medium';
        homeLink.appendChild(icon0);
        homeLink.appendChild(document.createTextNode('Home'));
        homeLink.onclick = (e) => {
            e.preventDefault();
            loadDirectory('');
        };
        homeLi.appendChild(homeLink);
    }
    breadcrumb.appendChild(homeLi);

    if (!path) return;

    // Split path into segments
    // Handle both forward and backward slashes just in case, though API should normalize
    const segments = path.split(/[/\\]/).filter(Boolean);
    let builtPath = '';

    segments.forEach((segment, index) => {
        const isLast = index === segments.length - 1;
        const li = document.createElement('li');
        li.className = 'breadcrumb-item';

        const folderIcon = document.createElement('i');
        folderIcon.className = isLast ? 'bi bi-folder2-open me-1 text-secondary' : 'bi bi-folder2 me-1 text-secondary';

        // Reconstruct path for this segment
        // Note: We need to be careful about how we join. 
        // If the original path started with /, we might need to handle that, 
        // but usually the API returns a clean path relative to DATA_DIR or absolute.
        // For simplicity, we'll assume the API handles the path string correctly when passed back.
        if (index === 0) {
            // If the path is absolute (starts with / on linux or C:\ on windows), 
            // the split might behave differently. 
            // However, for the breadcrumb UI, we just want the folder names.
            // We'll reconstruct the path cumulatively.
            // Actually, let's just use the segments.
            builtPath = segment;
            // If the original path started with a separator that got split out, we might need to prepend it?
            // Let's assume the path passed to loadDirectory is what we want to pass back.
            // If path starts with /, split gives empty string first.
            if (path.startsWith('/')) builtPath = '/' + builtPath;
            else if (path.includes(':\\') && index === 0) {
                // Windows drive letter, keep it as is
            }
        } else {
            builtPath += '/' + segment;
        }

        if (isLast) {
            li.classList.add('active');
            li.appendChild(folderIcon);
            li.appendChild(document.createTextNode(segment));
        } else {
            const link = document.createElement('a');
            link.href = '#';
            link.className = 'text-decoration-none';
            link.appendChild(folderIcon);
            link.appendChild(document.createTextNode(segment));
            
            // Capture the current value of builtPath
            const clickPath = builtPath;
            link.onclick = (e) => {
                e.preventDefault();
                loadDirectory(clickPath);
            };
            li.appendChild(link);
        }
        breadcrumb.appendChild(li);
    });

    // Update library header title if function exists (multi-library support)
    if (typeof updateLibraryHeaderTitle === 'function') {
        updateLibraryHeaderTitle(path);
    }
}

/**
 * Initialize IntersectionObserver for lazy loading thumbnails.
 */
function initLazyLoading() {
    if ('IntersectionObserver' in window) {
        const imageObserver = new IntersectionObserver((entries, observer) => {
            entries.forEach(entry => {
                if (entry.isIntersecting) {
                    const img = entry.target;
                    if (img.dataset.thumbnailPath) {
                        img.classList.remove('lazy');
                        observer.unobserve(img);
                        loadThumbnail(img);
                    } else if (img.dataset.src) {
                        img.src = img.dataset.src;
                        img.classList.remove('lazy');
                        observer.unobserve(img);
                    }
                }
            });
        });

        const lazyImages = document.querySelectorAll('img.lazy');
        lazyImages.forEach(img => {
            imageObserver.observe(img);
        });
    } else {
        // Fallback for older browsers
        const lazyImages = document.querySelectorAll('img.lazy');
        lazyImages.forEach(img => {
            img.classList.remove('lazy');
            if (img.dataset.thumbnailPath) {
                loadThumbnail(img);
            } else {
                img.src = img.dataset.src;
            }
        });
    }
}

/**
 * Initialize Bootstrap tooltips on .item-name elements that are actually truncated.
 * Only creates a tooltip when the text overflows (scrollWidth > clientWidth).
 * @param {HTMLElement} [container=document] - Scope to search within
 */
function initNameTooltips(container) {
    const root = container || document;
    root.querySelectorAll('.item-name').forEach(el => {
        // Dispose any existing tooltip first
        const existing = bootstrap.Tooltip.getInstance(el);
        if (existing) existing.dispose();

        if (el.scrollWidth > el.clientWidth) {
            // Text is truncated — restore title if we stashed it earlier
            if (!el.getAttribute('title') && el.dataset.originalTitle) {
                el.setAttribute('title', el.dataset.originalTitle);
            }
            new bootstrap.Tooltip(el, {
                placement: 'bottom',
                trigger: 'hover',
                customClass: 'item-name-tooltip'
            });
        } else {
            // Not truncated — suppress native tooltip but stash for later
            const title = el.getAttribute('title');
            if (title) {
                el.dataset.originalTitle = title;
                el.removeAttribute('title');
            }
        }
    });
}

/**
 * Dispose Bootstrap tooltips on .item-name elements to prevent memory leaks.
 * @param {HTMLElement} [container=document] - Scope to search within
 */
function disposeNameTooltips(container) {
    const root = container || document;
    root.querySelectorAll('.item-name').forEach(el => {
        const instance = bootstrap.Tooltip.getInstance(el);
        if (instance) instance.dispose();
    });
}

/**
 * Toggle loading state UI.
 * @param {boolean} loading
 */
function setLoading(loading) {
    isLoading = loading;
    const indicator = document.getElementById('loading-indicator');
    const grid = document.getElementById('file-grid');
    const empty = document.getElementById('empty-state');
    const pagination = document.getElementById('pagination-controls');

    // A hard load always supersedes a soft one, so never leave the dimmed state stuck
    if (grid) grid.classList.remove('grid-busy');
    if (pagination) {
        pagination.classList.remove('is-busy');
        pagination.removeAttribute('aria-busy');
    }

    if (loading) {
        if (indicator) indicator.style.display = 'block';
        if (grid) grid.style.display = 'none';
        if (empty) empty.style.display = 'none';
        const noMatches = document.getElementById('no-matches');
        if (noMatches) noMatches.replaceChildren();
        // Hidden only for full view swaps, which collapse the grid anyway — an in-place
        // page change goes through setPageBusy() instead so the pager stays put.
        if (pagination) pagination.style.display = 'none';
    } else {
        if (indicator) indicator.style.display = 'none';
        // grid display is handled in renderGrid
    }
}

/**
 * Show error message using Bootstrap Toast.
 * Contract setup wrapper for CLU streaming module
 */

/**
 * Show success message using Bootstrap Toast.
 * Contract setup wrapper for CLU streaming module
 */

/**
 * Format file size bytes to human readable string.
 * Contract setup wrapper for CLU streaming module
 */

// ---------------------------------------------------------------------------
// The issue badge's filename fallback -- used only when the server supplied no
// ci_number (not yet scanned, or tagged with an empty <Number>).
//
// Deliberately NOT a mirror of cbz_ops.rename.extract_comic_values: that parser
// logs at INFO on every match (nine sites), so running it once per row of a
// directory listing is exactly the per-item-INFO mistake CLAUDE.md records. The
// rules here are simpler and cover the display case:
//   - an explicit '#' or 'Issue' marker wins wherever it sits;
//   - otherwise the FIRST bare number token wins, because every trailing number
//     in a comic filename (a subtitle, a cover count, a mini-series count) comes
//     *after* the issue number and never before it.
//
// The old pattern set was unanchored and only required the digits to sit next to
// a "(YYYY)", so in "Captain America 008 - Book 1 (2005).cbz" the subtitle's "1"
// won -- and "001 - ... Part 1.cbz" gave the same "1", which is how two cards in
// one folder came to show #1. A "[2005]" bracket year, an underscore separator,
// a decimal issue and a negative issue all returned nothing, and because the
// read icon lives *inside* the badge that hid the read status too.
//
// Known unresolvable from a filename alone, and what ci_number is for:
//   - a series name ending in a bare number ("Batman 66 001" -> "66"); the
//     apostrophe form ("Batman '66 001") is correct;
//   - a name with no digits at all (a one-shot, a TPB) -> null, which after the
//     badge/read-icon split costs only the number, not the read state.
//
// Pattern sources are strings in the regex syntax JS and Python share (no
// lookbehind, no named groups) so tests/unit/test_issue_badge.py can run the
// same table server-side -- there is no JS test runner in this repo.
// ---------------------------------------------------------------------------

// A bare 4-digit year is skipped when any other candidate exists, so
// "2000 AD 2350 (2023)" and "1984 001 (1978)" resolve.
const BADGE_YEARISH = /^(19|20)\d{2}$/;

// 1000000 is spelled out for the same reason ONE_MILLION_ISSUE_PATTERN is in
// cbz_ops/rename.py: the DC "One Million" one-shots really are numbered
// 1,000,000, and every other capture here is bounded to \d{1,4}, which would
// truncate it to "1000".
const BADGE_ISSUE_PATTERNS = [
    String.raw`(?:^|[\s_(\[])#\s?(1000000|\d{1,4}(?:\.\w{1,4})?)(?!\d)`,
    String.raw`(?:^|[\s_])[Ii]ssue\s*#?\s?(1000000|\d{1,4}(?:\.\w{1,4})?)(?!\d)`,
];

// A bare token must start at the string start or after whitespace/underscore.
// That is what keeps "(2005)", "[2005]", "v6" and "'66" out of the candidates.
const BADGE_BARE_TOKEN =
    String.raw`(?:^|[\s_])(1000000|-\d{1,4}|\d{1,4}(?:\.\w{1,4})?)(?!\d)`;

/**
 * Extract issue number from comic filename.
 * @param {string} filename - The comic filename
 * @returns {string|null} - The issue number as written, or null if not found
 */
function extractIssueNumber(filename) {
    if (!filename) return null;
    let stem = String(filename).replace(/\.(cbz|cbr|cb7|cbt|zip|pdf)$/i, '');
    // The mini-series count is dropped up front for the same reason
    // extract_comic_values drops it: it sits exactly where the issue number's
    // trailing context is expected, so "008 of 12" otherwise reads as issue 12.
    stem = stem.replace(/\s*\(?\s*\bof\s+\d{1,4}\s*\)?/ig, '');

    for (const source of BADGE_ISSUE_PATTERNS) {
        const m = stem.match(new RegExp(source));
        if (m) return m[1];
    }

    const tokens = [];
    const bare = new RegExp(BADGE_BARE_TOKEN, 'g');
    let m;
    while ((m = bare.exec(stem)) !== null) tokens.push(m[1]);
    if (!tokens.length) return null;
    return tokens.find(t => !BADGE_YEARISH.test(t)) || tokens[0];
}

/**
 * Strip leading zeros from an issue number.
 *
 * Mirrors cbz_ops.rename._strip_issue_zeros: "008" -> "8", "012.1" -> "12.1",
 * "001.MU" -> "1.MU", "-01" -> "-1". A non-numeric head ("Annual") passes
 * through untouched. Never padStart: "-1".padStart(3, '0') is "0-1".
 *
 * @param {string} num - The issue number as written
 * @returns {string} - The issue number without leading zeros
 */
function stripIssueZeros(num) {
    const m = String(num).match(/^(-?)0*(\d+)(\..*)?$/);
    return m ? m[1] + m[2] + (m[3] || '') : String(num);
}

/**
 * The badge's issue number: the server's ComicInfo <Number> when the row has
 * one, else the filename fallback.
 *
 * ci_number is the same value the renamer, the sorter and the wanted-issue
 * matcher use, so the badge cannot disagree with the rest of the app about a
 * tagged file. A feeder mode that supplies no ciNumber (Recently Added,
 * Continue Reading, On the Stack, Missing XML, metadata browse) keeps the
 * filename answer.
 *
 * @param {Object} item - A grid item with .ciNumber and/or .name
 * @returns {string|null} - The number to print, or null to show no number
 */
function badgeIssueNumber(item) {
    const fromIndex = (item.ciNumber == null ? '' : String(item.ciNumber)).trim();
    // '' is a real stored value -- a file tagged with an empty <Number> -- so
    // blank means "fall back to the filename", not "this file has no number".
    const num = fromIndex || extractIssueNumber(item.name);
    if (!num) return null;
    // One rule for both sources, or a tagged "8" and an untagged "008" sit side
    // by side in the same folder reading #8 and #008. Matches the series page
    // (series.js) and the reading-list badge, which both strip.
    return stripIssueZeros(num);
}


// Handle browser back/forward buttons
// The entry's state carries folder, view, letter, search, page and scroll.
// Restoring must not push: a push here would wipe the Forward history.
window.onpopstate = (event) => {
    // A pending scroll save would land on the entry being entered.
    clearTimeout(navScrollSaveTimer);
    const nav = event.state || readNavStateFromUrl();
    // An entry with no state (a fragment jump, or one never stamped) is
    // described by its URL alone -- not by the folder the page first opened on.
    const path = (event.state && event.state.path !== undefined)
        ? event.state.path
        : readNavPathFromUrl();
    restoreNavState(path, nav);
};

// -- File Action Execution Functions --

let currentEventSource = null;

/**
 * Show the global progress indicator
 * Contract setup wrapper for CLU streaming module
 */

/**
 * Hide the global progress indicator
 * Contract setup wrapper for CLU streaming module
 */

/**
 * Refresh a specific thumbnail after an action completes
 * @param {string} filePath - The file path whose thumbnail should be refreshed
 */
function refreshThumbnail(filePath) {
    // Find the image element for this file path
    const grid = document.getElementById('file-grid');
    if (!grid) return;

    // Find all grid items
    const gridItems = grid.querySelectorAll('.grid-item.file');
    gridItems.forEach(item => {
        const nameEl = item.querySelector('.item-name');
        if (nameEl && nameEl.textContent === filePath.split('/').pop()) {
            const img = item.querySelector('.thumbnail');
            if (img && img.dataset.thumbnailPath) {
                // cache: 'reload' bypasses the cached cover and overwrites it,
                // so the next page view gets the new one too.
                img.classList.add('polling');
                img.src = CLU.staticUrl('images/loading.svg');
                loadThumbnail(img, { reload: true });
            }
        }
    });
}

/**
 * Execute a script action on a file
 * Contract setup wrapper for CLU.executeStreamingOp
 */
function executeScript(scriptType, filePath) {
    // Set up streaming contract for collection.js page-specific behavior
    window._cluStreaming = {
        onComplete: function (type, path) {
            refreshThumbnail(path);
        },
        onError: function () {}
    };
    CLU.executeStreamingOp(scriptType, filePath);
}

// Metadata contract for a single grid item. Shared by the provider search and
// Force Metadata Match, which answer with the same shape.
function setCollectionMetadataContract(filePath, fileName) {
    window._cluMetadata = {
        getLibraryId: function () { return null; },
        onMetadataFound: function (fp, data) {
            // The rename below resolves after this handler returns, so latch the
            // mode now rather than reading the global from inside the callback.
            const inMissingXmlMode = isMissingXmlMode;
            // Apply the user's custom-rename pattern, mirroring the Files page.
            // The metadata fetch only writes ComicInfo.xml; renaming is client-driven.
            CLU.maybeRenameAfterMetadata(filePath, fileName, data, function () {
                // Missing XML mode already dropped the item locally; reloading the
                // directory here would drop out of the view and reset pagination.
                if (!inMissingXmlMode) loadDirectory(currentPath, true);
            });
            refreshThumbnail(filePath);
            if (inMissingXmlMode) {
                const index = allItems.findIndex(i => i.path === filePath);
                if (index !== -1) allItems.splice(index, 1);
                clampCurrentPage();
                renderPage();
            } else {
                loadDirectory(currentPath, true);
            }
        },
        onBatchComplete: function () {
            loadDirectory(currentPath, true);
        }
    };
}

function fetchMetadataCollection(filePath, fileName) {
    setCollectionMetadataContract(filePath, fileName);
    CLU.searchMetadata(filePath, fileName);
}

function forceMetadataCollection(filePath, fileName) {
    setCollectionMetadataContract(filePath, fileName);
    CLU.forceMetadataMatch(filePath, fileName);
}

function fetchDirMetadataCollection(dirPath, dirName) {
    window._cluMetadata = {
        getLibraryId: function () { return null; },
        onMetadataFound: function () {
            loadDirectory(currentPath, true);
        },
        onBatchComplete: function () {
            loadDirectory(currentPath, true);
        }
    };
    CLU.fetchDirectoryMetadata(dirPath, dirName);
}

// ============================================================================
// INLINE EDIT FUNCTIONALITY
// ============================================================================

/**
 * Initialize edit mode for a CBZ file
 * @param {string} filePath - Path to the CBZ file to edit
 */
function initEditMode(filePath) {
    // Hide the file grid and other collection UI elements
    const librarySection = document.getElementById('library-section');
    if (librarySection) librarySection.style.display = 'none';

    // Show the edit section
    document.getElementById('edit').classList.remove('collapse');

    const container = document.getElementById('editInlineContainer');
    container.innerHTML = `<div class="d-flex justify-content-center my-3">
                                <button class="btn btn-primary" type="button" disabled>
                                    <span class="spinner-grow spinner-grow-sm" role="status" aria-hidden="true"></span>
                                    Unpacking CBZ File ...
                                </button>
                            </div>`;

    fetch('/edit', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ file_path: filePath })
    })
        .then(response => {
            if (!response.ok) {
                throw new Error("Failed to load edit content.");
            }
            return response.json();
        })
        .then(data => {
            document.getElementById('editInlineContainer').innerHTML = data.modal_body;
            document.getElementById('editInlineFolderName').value = data.folder_name;
            document.getElementById('editInlineZipFilePath').value = data.zip_file_path;
            document.getElementById('editInlineOriginalFilePath').value = data.original_file_path;
            CLU.sortInlineEditCards();

            // Setup form submit handler to prevent page navigation
            setupSaveFormHandler();
        })
        .catch(error => {
            container.innerHTML = `<div class="alert alert-danger" role="alert">
                    <strong>Error:</strong> ${error.message}
                </div>`;
            CLU.showError(error.message);
        });
}

/**
 * Setup form submit handler for save functionality
 */
function setupSaveFormHandler() {
    const form = document.getElementById('editInlineSaveForm');
    if (!form) return;

    // Remove any existing submit handlers
    const newForm = form.cloneNode(true);
    form.parentNode.replaceChild(newForm, form);

    newForm.addEventListener('submit', function (e) {
        e.preventDefault();

        const formData = new FormData(newForm);
        const data = {
            folder_name: formData.get('folder_name'),
            zip_file_path: formData.get('zip_file_path'),
            original_file_path: formData.get('original_file_path')
        };

        // Show progress indicator
        CLU.showProgressIndicator();
        const progressText = document.getElementById('progress-text');
        if (progressText) {
            progressText.textContent = 'Saving CBZ file...';
        }

        fetch('/save', {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json'
            },
            body: JSON.stringify(data)
        })
            .then(response => response.json())
            .then(result => {
                if (result.success) {
                    // Hide edit section and show collection grid
                    document.getElementById('edit').classList.add('collapse');
                    const librarySection = document.getElementById('library-section');
                    if (librarySection) librarySection.style.display = 'block';
                    document.getElementById('file-grid').style.display = 'grid';
                    const paginationControls = document.getElementById('pagination-controls');
                    if (paginationControls && allItems.length > itemsPerPage) {
                        paginationControls.style.display = 'block';
                    }

                    // Clear edit container
                    document.getElementById('editInlineContainer').innerHTML = '';

                    // Refresh the current view to show updated thumbnail (preserve current page)
                    setTimeout(() => {
                        refreshCurrentView(true);
                        CLU.hideProgressIndicator();
                    }, 500);
                } else {
                    CLU.showError('Error saving file: ' + (result.error || 'Unknown error'));
                    CLU.hideProgressIndicator();
                }
            })
            .catch(error => {
                console.error('Error:', error);
                CLU.showError('An error occurred while saving the file.');
                CLU.hideProgressIndicator();
            });
    });
}

// ============================================================================
// FREE-FORM CROP FUNCTIONALITY (delegated to clu-cbz-crop.js)
// ============================================================================

// (Dead code removed – original cropImageFreeForm/setupCropHandlers/confirmFreeFormCrop moved to clu-cbz-crop.js)
// Removed: _cropImageFreeForm_DEAD, setupCropHandlers, _confirmFreeFormCrop_DEAD

// ============================================================================
// MODAL-BASED EDIT FUNCTIONALITY
// ============================================================================

/**
 * Initialize edit mode - opens modal and loads CBZ contents
 * @param {string} filePath - Path to the CBZ file to edit
 */
function initEditMode(filePath) {
    // Store the file path for later use when saving
    currentEditFilePath = filePath;

    // Open the edit modal
    const editModal = new bootstrap.Modal(document.getElementById('editCBZModal'));
    const container = document.getElementById('editInlineContainer');

    // Show loading spinner
    container.innerHTML = `<div class="d-flex justify-content-center my-3">
                                <button class="btn btn-primary" type="button" disabled>
                                    <span class="spinner-grow spinner-grow-sm" role="status" aria-hidden="true"></span>
                                    Unpacking CBZ File ...
                                </button>
                            </div>`;

    editModal.show();

    // Update modal title with filename
    const filename = filePath.split('/').pop().split('\\').pop();
    document.getElementById('editCBZModalText').textContent = `Editing ${filename}`;

    // Setup drag-drop upload zone
    CLU.setupEditModalDropZone();

    // Load CBZ contents
    fetch('/edit', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ file_path: filePath })
    })
        .then(response => {
            if (!response.ok) {
                throw new Error("Failed to load edit content.");
            }
            return response.json();
        })
        .then(data => {
            document.getElementById('editInlineContainer').innerHTML = data.modal_body;
            document.getElementById('editInlineFolderName').value = data.folder_name;
            document.getElementById('editInlineZipFilePath').value = data.zip_file_path;
            document.getElementById('editInlineOriginalFilePath').value = data.original_file_path;
            CLU.sortInlineEditCards();
            CLU.initEditModalReorder();
        })
        .catch(error => {
            container.innerHTML = `<div class="alert alert-danger" role="alert">
                    <strong>Error:</strong> ${error.message}
                </div>`;
            CLU.showError(error.message);
        });
}

function saveEditedCBZ() {
    window._cluCbzEdit = {
        onSaveComplete: function (filePath) {
            document.getElementById('editInlineContainer').innerHTML = '';
            if (currentEditFilePath) {
                refreshThumbnail(currentEditFilePath);
            }
        }
    };
    CLU.saveEditedCBZ();
}

/**
 * Add a card for an uploaded file to the edit container
 * @param {string} filePath - Full path to uploaded file
 * @param {string} fileName - Name of the file
 */
function addUploadedFileCard(filePath, fileName) {
    const container = document.getElementById('editInlineContainer');
    if (!container) return;

    // Fetch image data as base64 for the card
    fetch('/get-image-data', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ target: filePath })
    })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                // Generate card HTML using existing function
                const cardHTML = CLU.generateCardHTML(fileName, data.imageData);
                container.insertAdjacentHTML('beforeend', cardHTML);

                // Re-sort cards
                CLU.sortInlineEditCards();
            } else {
                CLU.showError('Failed to load uploaded image: ' + (data.error || 'Unknown'));
            }
        })
        .catch(error => {
            console.error('Error loading uploaded image:', error);
            CLU.showError('Failed to load uploaded image');
        });
}

/**
 * Show upload progress toast
 * @param {number} fileCount - Number of files being uploaded
 */
function showUploadToast(fileCount) {
    // Remove existing toast if any
    hideUploadToast();

    const toast = document.createElement('div');
    toast.id = 'upload-progress-toast';
    toast.className = 'toast show position-fixed';
    toast.style.cssText = 'bottom: 20px; right: 20px; z-index: 9999;';
    toast.innerHTML = `
        <div class="toast-header bg-primary text-white">
            <strong class="me-auto">Uploading</strong>
        </div>
        <div class="toast-body d-flex align-items-center">
            <div class="spinner-border spinner-border-sm me-2" role="status"></div>
            <span>Uploading ${fileCount} file(s)...</span>
        </div>
    `;
    document.body.appendChild(toast);
}

/**
 * Hide upload progress toast
 */
function hideUploadToast() {
    const toast = document.getElementById('upload-progress-toast');
    if (toast) toast.remove();
}

// ============================================================================
// EDIT FILE FUNCTIONALITY
// ============================================================================

let currentEditFilePath = null; // Store the file path being edited

// ============================================================================
// COMIC READER BRIDGE
// ============================================================================
// Reader functionality is in reader.js (shared module).
// We bridge collection-specific data via window globals.

// _readerReadIssuesSet is published by loadReadIssues(), not here: that function
// REBINDS readIssuesSet, so a reference taken at parse time would be an orphan
// and reader.js would mark issues read into a Set nobody reads.
// allItems is reassigned on each directory load, so _readerAllItems is
// updated just before opening the reader in openFileDefault().




// The remaining reader functions are now in reader.js.
// Dummy anchor so the next edit target is findable.
void 0;

// Setup Update XML event listeners
document.addEventListener('DOMContentLoaded', () => {
    // Add event listener for Update XML confirm button
    const updateXmlBtn = document.getElementById('updateXmlConfirmBtn');
    if (updateXmlBtn) updateXmlBtn.addEventListener('click', CLU.submitUpdateXml);

    // Add event listener for Update XML field dropdown change
    const updateXmlFieldSelect = document.getElementById('updateXmlField');
    if (updateXmlFieldSelect) updateXmlFieldSelect.addEventListener('change', CLU.updateXmlFieldChanged);
});


// ============================================================================
// DELETE FILE FUNCTIONALITY
// ============================================================================

// (fileToDelete removed – delete handled by clu-delete.js)

/**
 * Open the Set Read Date modal
 * @param {string} comicPath - Path to the comic file
 * @param {boolean} isRead - Whether the comic is already marked as read
 */
function openSetReadDateModal(comicPath, isRead) {
    document.getElementById('readDateComicPath').value = comicPath;
    document.getElementById('setReadDateModalTitle').textContent =
        isRead ? 'Update Read Date' : 'Set Read Date';

    // Default to today
    const today = new Date().toISOString().split('T')[0];
    document.getElementById('readDateInput').value = today;

    new bootstrap.Modal(document.getElementById('setReadDateModal')).show();
}

/**
 * Submit the selected read date to the API
 */
function submitReadDate() {
    const comicPath = document.getElementById('readDateComicPath').value;
    const dateValue = document.getElementById('readDateInput').value;

    if (!dateValue) {
        CLU.showError('Please select a date');
        return;
    }

    // Combine selected date with current time
    const now = new Date();
    const timeStr = now.toTimeString().split(' ')[0];
    const readAt = `${dateValue}T${timeStr}`;

    fetch('/api/mark-comic-read', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: comicPath, read_at: readAt })
    })
        .then(r => r.json())
        .then(data => {
            if (data.success) {
                bootstrap.Modal.getInstance(document.getElementById('setReadDateModal')).hide();
                // Update UI - add to readIssuesSet, update icon
                readIssuesSet.add(comicPath);
                updateReadIcon(comicPath, true);
                CLU.showSuccess('Read date saved successfully');
            } else {
                CLU.showError(data.error || 'Failed to save read date');
            }
        })
        .catch(err => {
            CLU.showError('Error saving read date: ' + err.message);
        });
}

/**
 * Update the read icon for a specific comic path
 * @param {string} comicPath - Path to the comic
 * @param {boolean} isRead - Whether to show as read
 */
function updateReadIcon(comicPath, isRead) {
    // Find the grid item with this path and update its read icon
    document.querySelectorAll('.grid-item[data-path]').forEach(item => {
        if (item.dataset.path === comicPath) {
            applyReadStateToGridItem(item, isRead);
        }
    });
}

/**
 * The single read-state flip for one grid item: the badge icon plus the two
 * menu items whose label depends on it.
 *
 * Called from renderPage (at build time, on the clone), updateReadIcon (by path)
 * and applyReadIconsToGrid (back-fill), so none of the three can disagree about
 * what "read" looks like.
 *
 * @param {Element} gridItem - A .grid-item element or clone root
 * @param {boolean} isRead - Whether this comic is marked read
 */
function applyReadStateToGridItem(gridItem, isRead) {
    const readIcon = gridItem.querySelector('.read-icon');
    if (readIcon) {
        readIcon.classList.toggle('bi-book-fill', isRead);
        readIcon.classList.toggle('bi-book', !isRead);
    }
    const setReadDateText = gridItem.querySelector('.set-read-date-text');
    if (setReadDateText) {
        setReadDateText.textContent = isRead ? 'Update Read Date' : 'Set Read Date';
    }
    const markUnreadEl = gridItem.querySelector('.action-mark-unread');
    if (markUnreadEl) markUnreadEl.style.display = isRead ? '' : 'none';
    const hideHistoryEl = gridItem.querySelector('.action-hide-history');
    if (hideHistoryEl) hideHistoryEl.style.display = isRead ? '' : 'none';
}

/**
 * Back-fill every item on screen from readIssuesSet.
 *
 * Iterates the grid (one page, 24-500 items) and asks the Set, NOT the other way
 * round: readIssuesSet can hold tens of thousands of paths, and one
 * updateReadIcon call per read path would be one querySelectorAll per path.
 */
function applyReadIconsToGrid() {
    document.querySelectorAll('.grid-item.file[data-path]').forEach(el => {
        applyReadStateToGridItem(el, readIssuesSet.has(el.dataset.path));
    });
}

/**
 * Mark a read issue as unread by removing it from issues_read
 * @param {string} path - Full path to the comic file
 */
async function markIssueAsUnread(path) {
    try {
        const response = await fetch('/api/favorites/issues', {
            method: 'DELETE',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ path: path })
        });
        const data = await response.json();
        if (data.success) {
            readIssuesSet.delete(path);
            updateReadIcon(path, false);
            CLU.showSuccess('Marked as unread');
        } else {
            CLU.showError('Failed to mark as unread');
        }
    } catch (error) {
        console.error('Error marking as unread:', error);
        CLU.showError('Error marking as unread');
    }
}

/**
 * Hide a read issue from timeline and wrapped views
 * @param {string} path - Full path to the comic file
 */
async function hideFromHistory(path) {
    try {
        const response = await fetch('/api/favorites/issues/hide', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ path: path })
        });
        const data = await response.json();
        if (data.success) {
            CLU.showSuccess('Hidden from history');
        } else {
            CLU.showError('Failed to hide from history');
        }
    } catch (error) {
        console.error('Error hiding from history:', error);
        CLU.showError('Error hiding from history');
    }
}

// ── Delete – contract setup for clu-delete.js ──────────────────────────────
function showDeleteConfirmation(item) {
    window._cluDelete = {
        onDeleteComplete: function (path) {
            const index = allItems.findIndex(i => i.path === path);
            if (index !== -1) allItems.splice(index, 1);
            renderPage();
            CLU.showSuccess('File deleted successfully');
        }
    };
    CLU.showDeleteConfirmation(item.path, item.name, {
        size: item.size,
        type: item.type,
        showDetails: true
    });
}
function confirmDeleteFile() { CLU.confirmDelete(); }

/**
 * Load favorite publishers for the dashboard swiper
 */
async function loadFavoritePublishers() {
    const swiper = document.querySelector('#favoritesSwiper .swiper-wrapper');
    if (!swiper) return;

    try {
        // Fetch favorites and root directory data in parallel
        const [favResponse, browseResponse] = await Promise.all([
            fetch('/api/favorites/publishers'),
            fetch('/api/browse')  // no path: the default library root
        ]);

        const favData = await favResponse.json();
        const browseData = await browseResponse.json();

        // Store favorite paths globally for grid item sync
        window.favoritePaths = new Set(
            favData.success && favData.publishers
                ? favData.publishers.map(p => p.publisher_path)
                : []
        );

        if (!favData.success || !favData.publishers.length) {
            // Show empty state
            swiper.innerHTML = `
                <div class="swiper-slide">
                    <div class="dashboard-card text-center p-4">
                        <i class="bi bi-bookmark-heart text-muted" style="font-size: 3rem;"></i>
                        <p class="text-muted mt-2">No favorites yet</p>
                    </div>
                </div>
            `;
            return;
        }

        // Create a map of publisher paths to their info from browse data
        const publisherMap = {};
        if (browseData.directories) {
            browseData.directories.forEach(dir => {
                const fullPath = `${browseData.current_path}/${dir.name}`;
                publisherMap[fullPath] = {
                    name: dir.name,
                    hasThumbnail: dir.has_thumbnail || false,
                    thumbnailUrl: dir.thumbnail_url || null,
                    folderCount: dir.folder_count || 0,
                    fileCount: dir.file_count || 0
                };
            });
        }

        // Build publisher details from favorites, enriched with browse data
        const publisherDetails = favData.publishers.map(pub => {
            const info = publisherMap[pub.publisher_path] || {};
            return {
                path: pub.publisher_path,
                name: info.name || pub.publisher_path.split('/').pop(),
                hasThumbnail: info.hasThumbnail || false,
                thumbnailUrl: info.thumbnailUrl || null,
                folderCount: info.folderCount || 0,
                fileCount: info.fileCount || 0
            };
        });

        // Render slides with same structure as grid-item folders
        // Paths and names come from the filesystem: they are escaped into
        // attributes/text and the clicks are handled by onDashboardClick via
        // data-dash-action, never by an onclick string (a folder named
        // "Devil's Due" used to end the JS string literal).
        swiper.innerHTML = publisherDetails.map(pub => {
            const path = CLU.escapeHtml(pub.path);
            const name = CLU.escapeHtml(pub.name);
            return `
            <div class="swiper-slide">
                <div class="dashboard-card${pub.hasThumbnail ? ' has-thumbnail' : ''}" data-path="${path}" data-dash-action="open-folder">
                    <div class="dashboard-card-img-container">
                        <img src="${CLU.escapeHtml(pub.thumbnailUrl || '')}" alt="${name}" class="thumbnail" style="${pub.hasThumbnail ? '' : 'display: none;'}">
                        <div class="icon-overlay" style="${pub.hasThumbnail ? 'display: none;' : ''}">
                            <i class="bi bi-folder-fill"></i>
                        </div>
                        <button aria-label="Remove from Favorites" class="favorite-button favorited" data-dash-action="remove-favorite" data-path="${path}" data-name="${name}" title="Remove from Favorites">
                            <i class="bi bi-bookmark-heart-fill"></i>
                        </button>
                    </div>
                    <div class="dashboard-card-body">
                        <div class="text-truncate item-name" title="${name}">${name}</div>
                        <small class="item-meta${pub.folderCount === null ? ' metadata-loading' : ''}">${pub.folderCount === null ? 'Loading...' :
                    [
                        pub.folderCount > 0 ? `${pub.folderCount} folder${pub.folderCount !== 1 ? 's' : ''}` : '',
                        pub.fileCount > 0 ? `${pub.fileCount} file${pub.fileCount !== 1 ? 's' : ''}` : ''
                    ].filter(Boolean).join(' | ') || 'Empty'
                }</small>
                    </div>
                </div>
            </div>
        `}).join('');

        initNameTooltips(swiper);

        // Load thumbnails progressively for favorites that don't have them
        const pathsNeedingThumbnails = publisherDetails
            .filter(pub => !pub.hasThumbnail)
            .map(pub => pub.path);

        if (pathsNeedingThumbnails.length > 0) {
            loadDashboardThumbnails(pathsNeedingThumbnails);
        }

        // Load metadata progressively if counts are null
        const pathsNeedingMetadata = publisherDetails
            .filter(pub => pub.folderCount === null)
            .map(pub => pub.path);

        if (pathsNeedingMetadata.length > 0) {
            loadDashboardMetadata(pathsNeedingMetadata);
        }

    } catch (error) {
        console.error('Error loading favorite publishers:', error);
    }
}

/**
 * Load thumbnails for dashboard cards progressively
 * @param {Array<string>} paths - Paths to load thumbnails for
 */
async function loadDashboardThumbnails(paths) {
    try {
        const response = await fetch('/api/browse-thumbnails', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ paths: paths })
        });

        if (!response.ok) return;
        const data = await response.json();

        // Update dashboard cards with received thumbnails
        Object.entries(data.thumbnails).forEach(([path, thumbData]) => {
            if (thumbData.has_thumbnail) {
                const card = document.querySelector(`.dashboard-card[data-path="${CSS.escape(path)}"]`);
                if (card) {
                    const img = card.querySelector('.thumbnail');
                    const iconOverlay = card.querySelector('.icon-overlay');

                    if (img) {
                        img.src = thumbData.thumbnail_url;
                        img.style.display = '';
                    }
                    if (iconOverlay) {
                        iconOverlay.style.display = 'none';
                    }
                    card.classList.add('has-thumbnail');
                }
            }
        });
    } catch (error) {
        console.error('Error loading dashboard thumbnails:', error);
    }
}

/**
 * Load metadata for dashboard cards progressively
 * @param {Array<string>} paths - Paths to load metadata for
 */
async function loadDashboardMetadata(paths) {
    try {
        const response = await fetch('/api/browse-metadata', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ paths: paths })
        });

        if (!response.ok) return;
        const data = await response.json();

        // Update dashboard cards with received metadata
        Object.entries(data.metadata).forEach(([path, meta]) => {
            const card = document.querySelector(`.dashboard-card[data-path="${CSS.escape(path)}"]`);
            if (card) {
                const metaEl = card.querySelector('.item-meta');
                if (metaEl) {
                    metaEl.classList.remove('metadata-loading');
                    const parts = [];
                    if (meta.folder_count > 0) {
                        parts.push(`${meta.folder_count} folder${meta.folder_count !== 1 ? 's' : ''}`);
                    }
                    if (meta.file_count > 0) {
                        parts.push(`${meta.file_count} file${meta.file_count !== 1 ? 's' : ''}`);
                    }
                    metaEl.textContent = parts.length > 0 ? parts.join(' | ') : 'Empty';
                }
            }
        });
    } catch (error) {
        console.error('Error loading dashboard metadata:', error);
    }
}

/**
 * Build a Want to Read slide for a bookmarked reading list.
 *
 * Reading lists have no path, so they render from their own card data
 * (cover stack + read progress) and open the list page rather than navigating
 * the collection tree.
 */
function renderWantToReadListSlide(list) {
    const name = CLU.escapeHtml(list.name || 'Untitled list');
    const listId = Number(list.id);
    const cover = (list.covers && list.covers.length) ? list.covers[0] : null;
    const thumbnailUrl = cover ? `/api/thumbnail?path=${encodeURIComponent(cover)}` : '';
    const total = list.entry_count || 0;
    const read = list.read_count || 0;
    const percent = total > 0 ? Math.round((read / total) * 100) : 0;

    return `
    <div class="swiper-slide">
        <div class="dashboard-card${cover ? ' has-thumbnail' : ''}" data-reading-list-id="${listId}"
             data-dash-action="open-reading-list">
            <div class="dashboard-card-img-container">
                <img src="${CLU.escapeHtml(thumbnailUrl)}" alt="${name}" class="thumbnail" style="${cover ? '' : 'display: none;'}">
                <div class="icon-overlay" style="${cover ? 'display: none;' : ''}">
                    <i class="bi bi-journal-album"></i>
                </div>
                <div class="progress" style="height: 4px; position: absolute; bottom: 0; left: 0; width: 100%; border-radius: 0;">
                    <div class="progress-bar bg-warning" role="progressbar" style="width: ${percent}%"
                         aria-valuenow="${percent}" aria-valuemin="0" aria-valuemax="100"></div>
                </div>
                <button aria-label="Remove from Want to Read" class="to-read-button marked"
                        data-dash-action="remove-reading-list" data-reading-list-id="${listId}" data-name="${name}"
                        title="Remove from Want to Read">
                    <i class="bi bi-bookmark"></i>
                </button>
            </div>
            <div class="dashboard-card-body">
                <div class="text-truncate item-name" title="${name}">${name}</div>
                <small class="text-muted">Reading List &bull; ${read}/${total}</small>
            </div>
        </div>
    </div>`;
}

/**
 * Load 'Want to Read' items for the dashboard swiper.
 *
 * Two sources: path-based files/folders (to_read) and bookmarked reading lists
 * (reading_list_to_read). Lists render first, as one card each.
 */
async function loadWantToRead() {
    const swiper = document.querySelector('#wantToReadSwiper .swiper-wrapper');
    if (!swiper) return;

    try {
        const [response, listResponse] = await Promise.all([
            fetch('/api/favorites/to-read'),
            fetch('/api/favorites/to-read/reading-lists')
        ]);
        const data = await response.json();
        const listData = await listResponse.json().catch(() => ({}));

        const readingLists = (listData.success && listData.lists) ? listData.lists : [];

        // Store to-read paths globally for grid item sync
        window.toReadPaths = new Set(
            data.success && data.items
                ? data.items.map(item => item.path)
                : []
        );
        // Same idea for reading lists, keyed by id — used by the Reading Lists page.
        window.toReadListIds = new Set(readingLists.map(l => l.id));

        const listSlides = readingLists.map(renderWantToReadListSlide).join('');

        if (!data.success || !data.items.length) {
            // Show empty state only when neither source has anything
            swiper.innerHTML = listSlides || `
                <div class="swiper-slide">
                    <div class="dashboard-card text-center p-4">
                        <i class="bi bi-bookmark-plus text-muted" style="font-size: 3rem;"></i>
                        <p class="text-muted mt-2">No items to read yet</p>
                    </div>
                </div>
            `;
            if (listSlides) initNameTooltips(swiper);
            return;
        }

        // Separate folders and files
        const folders = data.items.filter(item => item.type === 'folder');
        const files = data.items.filter(item => item.type === 'file');

        // Fetch folder thumbnails if there are folders
        let folderThumbnails = {};
        if (folders.length > 0) {
            try {
                const thumbResponse = await fetch('/api/browse-thumbnails', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ paths: folders.map(f => f.path) })
                });
                const thumbData = await thumbResponse.json();
                folderThumbnails = thumbData.thumbnails || {};
            } catch (e) {
                console.error('Error fetching folder thumbnails:', e);
            }
        }

        // Render slides — reading lists first, then the path-based items
        swiper.innerHTML = listSlides + data.items.map(item => {
            const name = CLU.escapeHtml(item.name || item.path.split('/').pop());
            const path = CLU.escapeHtml(item.path);
            const type = item.type === 'file' ? 'file' : 'folder';
            const isFile = item.type === 'file';

            let thumbnailUrl = '';
            let hasThumbnail = false;

            if (isFile) {
                thumbnailUrl = `/api/thumbnail?path=${encodeURIComponent(item.path)}`;
                hasThumbnail = true;
            } else {
                // Check if folder has a thumbnail
                const folderThumb = folderThumbnails[item.path];
                if (folderThumb && folderThumb.has_thumbnail) {
                    thumbnailUrl = folderThumb.thumbnail_url;
                    hasThumbnail = true;
                }
            }

            return `
            <div class="swiper-slide">
                <div class="dashboard-card${hasThumbnail ? ' has-thumbnail' : ''}" data-path="${path}" data-type="${type}" data-dash-action="open-item">
                    <div class="dashboard-card-img-container">
                        <img src="${CLU.escapeHtml(thumbnailUrl)}" alt="${name}" class="thumbnail" style="${hasThumbnail ? '' : 'display: none;'}">
                        <div class="icon-overlay" style="${hasThumbnail ? 'display: none;' : ''}">
                            <i class="bi bi-folder-fill"></i>
                        </div>
                        <button aria-label="Remove from To Read" class="to-read-button marked" data-dash-action="remove-to-read" data-path="${path}" data-name="${name}" title="Remove from To Read">
                            <i class="bi bi-bookmark"></i>
                        </button>
                    </div>
                    <div class="dashboard-card-body">
                        <div class="text-truncate item-name" title="${name}">${name}</div>
                        <small class="text-muted">${item.type === 'folder' ? 'Folder' : 'Comic'}</small>
                    </div>
                </div>
            </div>
        `}).join('');

        initNameTooltips(swiper);

    } catch (error) {
        console.error('Error loading want to read items:', error);
    }
}

/**
 * Load new releases into the dashboard swiper
 */
async function loadNewReleasesSwiper() {
    const swiper = document.querySelector('#newReleasesSwiper .swiper-wrapper');
    if (!swiper) return;

    try {
        const response = await fetch('/api/new-releases?limit=10');
        const data = await response.json();

        if (!data.success || !data.items || !data.items.length) {
            swiper.innerHTML = `
                <div class="swiper-slide">
                    <div class="dashboard-card text-center p-4">
                        <i class="bi bi-calendar-event text-muted" style="font-size: 3rem;"></i>
                        <p class="text-muted mt-2">No new releases yet. Map a series to see its issues here.</p>
                    </div>
                </div>`;
            return;
        }

        swiper.innerHTML = data.items.map(item => {
            const number = (item.issue_number == null ? '' : String(item.issue_number)).trim();
            const label = number
                ? `${item.series_name} #${stripIssueZeros(number)}`
                : item.series_name;
            const name = CLU.escapeHtml(label);
            const path = CLU.escapeHtml(item.file_path);
            const thumbnailUrl = `/api/thumbnail?path=${encodeURIComponent(item.file_path)}`;
            const released = CLU.escapeHtml(formatStoreDate(item.store_date));

            return `
            <div class="swiper-slide">
                <div class="dashboard-card has-thumbnail" data-path="${path}" data-dash-action="open-reader">
                    <div class="dashboard-card-img-container">
                        <img src="${CLU.staticUrl('images/loading.svg')}" data-thumbnail="${CLU.escapeHtml(thumbnailUrl)}" alt="${name}" class="thumbnail">
                    </div>
                    <div class="dashboard-card-body">
                        <div class="text-truncate item-name" title="${name}">${name}</div>
                        <small class="text-muted">${released}</small>
                    </div>
                </div>
            </div>
        `}).join('');

        initSwiperThumbnails(swiper);
        initNameTooltips(swiper);

    } catch (error) {
        console.error('Error loading new releases:', error);
    }
}

/**
 * Load recently added files into the dashboard swiper
 */
async function loadRecentlyAddedSwiper() {
    const swiper = document.querySelector('#recentAddedSwiper .swiper-wrapper');
    if (!swiper) return;

    try {
        const response = await fetch('/list-recent-files?limit=10');
        const data = await response.json();

        if (!data.success || !data.files || !data.files.length) {
            // Show empty state
            swiper.innerHTML = `
                <div class="swiper-slide">
                    <div class="dashboard-card text-center p-4">
                        <i class="bi bi-clock-history text-muted" style="font-size: 3rem;"></i>
                        <p class="text-muted mt-2">No recently added files</p>
                    </div>
                </div>
            `;
            return;
        }

        // Helper to format relative time
        const formatTimeAgo = (dateStr) => {
            const date = new Date(dateStr);
            const now = new Date();
            const diffMs = now - date;
            const diffDays = Math.floor(diffMs / (1000 * 60 * 60 * 24));

            if (diffDays === 0) return 'Added Today';
            if (diffDays === 1) return 'Added Yesterday';
            if (diffDays < 7) return `Added ${diffDays} days ago`;
            if (diffDays < 30) return `Added ${Math.floor(diffDays / 7)} week${Math.floor(diffDays / 7) > 1 ? 's' : ''} ago`;
            return `Added ${Math.floor(diffDays / 30)} month${Math.floor(diffDays / 30) > 1 ? 's' : ''} ago`;
        };

        // Render slides
        swiper.innerHTML = data.files.map(file => {
            const name = CLU.escapeHtml(file.file_name);
            const path = CLU.escapeHtml(file.file_path);
            const thumbnailUrl = `/api/thumbnail?path=${encodeURIComponent(file.file_path)}`;
            const timeAgo = formatTimeAgo(file.added_at);

            return `
            <div class="swiper-slide">
                <div class="dashboard-card has-thumbnail" data-path="${path}" data-dash-action="open-reader">
                    <div class="dashboard-card-img-container">
                        <img src="${CLU.staticUrl('images/loading.svg')}" data-thumbnail="${CLU.escapeHtml(thumbnailUrl)}" alt="${name}" class="thumbnail">
                    </div>
                    <div class="dashboard-card-body">
                        <div class="text-truncate item-name" title="${name}">${name}</div>
                        <small class="text-muted">${timeAgo}</small>
                    </div>
                </div>
            </div>
        `}).join('');

        initSwiperThumbnails(swiper);
        initNameTooltips(swiper);

    } catch (error) {
        console.error('Error loading recently added files:', error);
    }
}

async function loadContinueReadingSwiper() {
    const swiper = document.querySelector('#continueReadingSwiper .swiper-wrapper');
    if (!swiper) return;

    try {
        const response = await fetch('/api/continue-reading?limit=10');
        const data = await response.json();

        if (!data.success || !data.items || !data.items.length) {
            // Show empty state
            swiper.innerHTML = `
                <div class="swiper-slide">
                    <div class="dashboard-card text-center p-4">
                        <i class="bi bi-book-half text-muted" style="font-size: 3rem;"></i>
                        <p class="text-muted mt-2">No comics in progress</p>
                    </div>
                </div>
            `;
            return;
        }

        // Helper to format relative time for reading
        const formatReadTimeAgo = (dateStr) => {
            const date = new Date(dateStr);
            const now = new Date();
            const diffMs = now - date;
            const diffDays = Math.floor(diffMs / (1000 * 60 * 60 * 24));

            if (diffDays === 0) return 'Read Today';
            if (diffDays === 1) return 'Read Yesterday';
            if (diffDays < 7) return `Read ${diffDays} days ago`;
            if (diffDays < 30) return `Read ${Math.floor(diffDays / 7)} week${Math.floor(diffDays / 7) > 1 ? 's' : ''} ago`;
            return `Read ${Math.floor(diffDays / 30)} month${Math.floor(diffDays / 30) > 1 ? 's' : ''} ago`;
        };

        // Render slides
        swiper.innerHTML = data.items.map(item => {
            const name = CLU.escapeHtml(item.file_name);
            const path = CLU.escapeHtml(item.comic_path);
            const thumbnailUrl = `/api/thumbnail?path=${encodeURIComponent(item.comic_path)}`;
            const timeAgo = formatReadTimeAgo(item.updated_at);
            const progress = Number(item.progress_percent) || 0;
            const pageInfo = item.total_pages ? `Page ${Number(item.page_number) + 1} of ${Number(item.total_pages)}` : `${progress}%`;

            return `
            <div class="swiper-slide">
                <div class="dashboard-card has-thumbnail" data-path="${path}" data-dash-action="open-reader">
                    <div class="dashboard-card-img-container">
                        <img src="${CLU.staticUrl('images/loading.svg')}" data-thumbnail="${CLU.escapeHtml(thumbnailUrl)}" alt="${name}" class="thumbnail">
                        <div class="progress" style="height: 4px; position: absolute; bottom: 0; left: 0; width: 100%; border-radius: 0;">
                            <div class="progress-bar bg-info" role="progressbar" style="width: ${progress}%" aria-valuenow="${progress}" aria-valuemin="0" aria-valuemax="100"></div>
                        </div>
                        <button aria-label="Mark as Unread" class="mark-unread-btn" data-dash-action="mark-unread" data-path="${path}" title="Mark as Unread">
                            <i class="bi bi-x-circle-fill"></i>
                        </button>
                    </div>
                    <div class="dashboard-card-body">
                        <div class="text-truncate item-name" title="${name}">${name}</div>
                        <small class="text-muted">${pageInfo}<br/>${timeAgo}</small>
                    </div>
                </div>
            </div>
        `}).join('');

        initSwiperThumbnails(swiper);
        initNameTooltips(swiper);

    } catch (error) {
        console.error('Error loading continue reading items:', error);
    }
}

/**
 * Load On the Stack swiper (next unread issues for subscribed series)
 */
async function loadOnTheStackSwiper() {
    const swiper = document.querySelector('#onTheStackSwiper .swiper-wrapper');
    if (!swiper) return;

    try {
        const response = await fetch('/api/on-the-stack?limit=10');
        const data = await response.json();

        if (!data.success || !data.items || !data.items.length) {
            swiper.innerHTML = `
                <div class="swiper-slide">
                    <div class="dashboard-card text-center p-4">
                        <i class="bi bi-layers text-muted" style="font-size: 3rem;"></i>
                        <p class="text-muted mt-2">No new issues to read</p>
                    </div>
                </div>
            `;
            return;
        }

        const formatReadTimeAgo = (dateStr) => {
            if (!dateStr) return '';
            const date = new Date(dateStr);
            const now = new Date();
            const diffMs = now - date;
            const diffDays = Math.floor(diffMs / (1000 * 60 * 60 * 24));

            if (diffDays === 0) return 'Read Today';
            if (diffDays === 1) return 'Read Yesterday';
            if (diffDays < 7) return `Read ${diffDays} days ago`;
            if (diffDays < 30) return `Read ${Math.floor(diffDays / 7)} week${Math.floor(diffDays / 7) > 1 ? 's' : ''} ago`;
            return `Read ${Math.floor(diffDays / 30)} month${Math.floor(diffDays / 30) > 1 ? 's' : ''} ago`;
        };

        swiper.innerHTML = data.items.map(item => {
            const thumbnailUrl = `/api/thumbnail?path=${encodeURIComponent(item.file_path)}`;
            const timeAgo = formatReadTimeAgo(item.last_read_at);
            // Make it obvious when a next-up issue came from a bookmarked
            // reading list rather than a series subscription.
            const listName = CLU.escapeHtml(item.reading_list_name);
            const fileName = CLU.escapeHtml(item.file_name);
            // The badge links to its list. It is a real <a> (middle-click and
            // "open in new tab" work), and data-dash-action="follow-link"
            // keeps the click from also opening the reader via the card.
            const badgeClass = 'badge bg-warning text-dark mt-1 text-truncate mw-100 d-inline-block';
            const badgeInner = `<i class="bi bi-journal-bookmark me-1"></i>${listName}`;
            const listId = Number(item.reading_list_id);
            let listBadge = '';
            if (item.source === 'reading_list') {
                listBadge = Number.isInteger(listId) && listId > 0
                    ? `<a class="${badgeClass} text-decoration-none" href="${CLU.escapeHtml(CLU.url('/reading-lists/' + listId))}" data-dash-action="follow-link" title="${listName}">${badgeInner}</a>`
                    : `<span class="${badgeClass}" title="${listName}">${badgeInner}</span>`;
            }
            return `
            <div class="swiper-slide">
                <div class="dashboard-card has-thumbnail" data-path="${CLU.escapeHtml(item.file_path)}"
                     data-dash-action="open-reader">
                    <div class="dashboard-card-img-container">
                        <img src="${CLU.staticUrl('images/loading.svg')}" data-thumbnail="${CLU.escapeHtml(thumbnailUrl)}" alt="${fileName}" class="thumbnail">
                    </div>
                    <div class="dashboard-card-body">
                        <div class="text-truncate item-name" title="${fileName}">${fileName}</div>
                        <small class="text-muted">${CLU.escapeHtml(item.series_name)} #${CLU.escapeHtml(item.issue_number)}<br/>${timeAgo}</small>
                        ${listBadge}
                    </div>
                </div>
            </div>`;
        }).join('');

        initSwiperThumbnails(swiper);
        initNameTooltips(swiper);

    } catch (error) {
        console.error('Error loading on the stack items:', error);
    }
}

/**
 * Load On the Stack full-page view
 * @param {boolean} preservePage - If true, keep current page
 */
async function loadOnTheStack(preservePage = false) {
    if (isLoading) return;
    setLoading(true);
    folderViewPath = currentPath;
    isOnTheStackMode = true;

    try {
        const response = await fetch('/api/on-the-stack?limit=100');
        if (!response.ok) {
            throw new Error(`HTTP error! status: ${response.status}`);
        }
        const data = await response.json();

        allItems = (data.items || []).map(item => ({
            name: item.file_name,
            path: item.file_path,
            type: 'file',
            series_name: item.series_name,
            issue_number: item.issue_number,
        }));

        if (!preservePage) {
            currentPage = 1;
            currentFilter = 'all';
            gridSearchTerm = '';
            gridSearchRaw = '';
        }

        updateBreadcrumb('On the Stack');

        document.getElementById('gridFilterButtons').hidden = true;

        const searchInput = document.querySelector('#gridSearchRow input');
        if (searchInput) {
            CLU.setSearchLabel(searchInput, gridSearchLabel());
        }

        const dashboardSections = document.getElementById('dashboard-sections');
        if (dashboardSections) {
            dashboardSections.querySelectorAll('.dashboard-section:not(#library-section)').forEach(el => {
                el.style.display = 'none';
            });
        }

        const viewToggleButtons = document.getElementById('viewToggleButtons');
        const folderViewBtn = document.getElementById('folderViewBtn');
        const allBooksBtn = document.getElementById('allBooksBtn');
        if (viewToggleButtons && folderViewBtn) {
            viewToggleButtons.style.display = 'block';
            folderViewBtn.style.display = 'inline-block';
            if (allBooksBtn) allBooksBtn.style.display = 'none';
        }

        renderPage();
        setLoading(false);

    } catch (error) {
        console.error('Error loading on the stack items:', error);
        CLU.showError('Failed to load on the stack items: ' + error.message);
        isOnTheStackMode = false;
        setLoading(false);
    }
}

/**
 * Mark a comic as unread by deleting its reading position
 * @param {string} path - Full path to the comic file
 */
async function markAsUnread(path) {
    try {
        const response = await fetch(`/api/reading-position?path=${encodeURIComponent(path)}`, {
            method: 'DELETE'
        });
        const data = await response.json();

        if (data.success) {
            // Refresh the Continue Reading swiper to remove the item
            loadContinueReadingSwiper();
            showSuccessToast('Marked as unread');
        } else {
            showErrorToast('Failed to mark as unread');
        }
    } catch (error) {
        console.error('Error marking as unread:', error);
        showErrorToast('Error marking as unread');
    }
}

/**
 * Open the comic reader for a specific file path
 * @param {string} path - Full path to the comic file
 */
async function openReaderForFile(path) {
    const parentPath = path.substring(0, path.lastIndexOf('/'));
    const fileName = path.substring(path.lastIndexOf('/') + 1);

    // If another directory load is already in flight (e.g. a slow root listing),
    // loadDirectory() returns immediately and leaves allItems stale. Fetch the
    // parent folder directly so the reader opens without a misleading warning.
    if (isLoading) {
        try {
            const response = await fetch(`/api/browse?path=${encodeURIComponent(parentPath)}`);
            if (!response.ok) {
                throw new Error(`HTTP error! status: ${response.status}`);
            }
            const data = await response.json();
            const hiddenFiles = new Set(['cvinfo']);
            const directItems = (data.files || [])
                .filter(file => !hiddenFiles.has(file.name.toLowerCase()))
                .map(file => ({
                    name: file.name,
                    type: 'file',
                    path: file.path || (data.current_path ? `${data.current_path}/${file.name}` : file.name),
                    size: file.size,
                    hasThumbnail: file.has_thumbnail,
                    thumbnailUrl: file.thumbnail_url,
                    hasComicinfo: file.has_comicinfo,
                    ciNumber: file.ci_number
                }));
            const target = directItems.find(i => i.name === fileName);
            if (!target) {
                CLU.showToast('Open Reader', 'File no longer in this folder.', 'warning');
                return;
            }
            if (target.hasThumbnail) {
                window._readerAllItems = directItems;
                openComicReader(target.path);
            } else if (target.name.toLowerCase().endsWith('.txt')) {
                openTextFileViewer(target.path, target.name);
            }
        } catch (error) {
            console.error('Error opening file from dashboard:', error);
            CLU.showError(error.message);
        }
        return;
    }

    await loadDirectory(parentPath);

    const target = allItems.find(i => i.type === 'file' && i.name === fileName);
    if (!target) {
        CLU.showToast('Open Reader', 'File no longer in this folder.', 'warning');
        return;
    }

    // Jump to the page containing the target so closing the reader leaves the user in context.
    const filtered = getFilteredItems();
    const idx = filtered.indexOf(target);
    const page = idx >= 0 ? Math.floor(idx / itemsPerPage) + 1 : 1;
    if (page !== currentPage) {
        changePage(page);
    }

    openFileDefault(target);
}

/**
 * Navigate to an item from the dashboard
 * @param {string} path - Path to the item
 * @param {string} type - 'file' or 'folder'
 */
function navigateToItem(path, type) {
    if (type === 'folder') {
        loadDirectory(path);
    } else {
        // For files, navigate to parent folder
        const parentPath = path.substring(0, path.lastIndexOf('/'));
        loadDirectory(parentPath);
    }
}

/**
 * Remove an item from 'To Read' via the dashboard swiper
 * @param {string} path - Path to the item
 * @param {string} name - Name of the item
 * @param {HTMLElement} button - The button element
 */
function removeFromWantToRead(path, name, button) {
    fetch('/api/favorites/to-read', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: path })
    })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                // Remove the slide from swiper
                const slide = button.closest('.swiper-slide');
                if (slide) slide.remove();

                // Sync global toReadPaths
                window.toReadPaths?.delete(path);

                // Update grid item if visible
                const gridItem = document.querySelector(`.grid-item[data-path="${CSS.escape(path)}"]`);
                if (gridItem) {
                    const gridBtn = gridItem.querySelector('.to-read-button');
                    if (gridBtn) {
                        gridBtn.classList.remove('marked');
                        const gridIcon = gridBtn.querySelector('i');
                        if (gridIcon) gridIcon.className = 'bi bi-bookmark-plus';
                        gridBtn.title = 'Add to To Read';
                    }
                }

                CLU.showSuccess(`${name} removed from To Read`);
            } else {
                CLU.showError('Failed to remove from To Read: ' + (data.error || 'Unknown error'));
            }
        })
        .catch(error => {
            console.error('Error removing from To Read:', error);
            CLU.showError('Failed to remove from To Read');
        });
}

/**
 * Remove a reading list from 'Want to Read' via the dashboard swiper
 * @param {number} listId - Reading list id
 * @param {string} name - Name of the list
 * @param {HTMLElement} button - The button element
 */
function removeReadingListFromWantToRead(listId, name, button) {
    fetch('/api/favorites/to-read/reading-lists', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ list_id: listId })
    })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                const slide = button.closest('.swiper-slide');
                if (slide) slide.remove();

                window.toReadListIds?.delete(listId);

                CLU.showSuccess(`${name} removed from Want to Read`);
            } else {
                CLU.showError('Failed to remove from Want to Read: ' + (data.error || 'Unknown error'));
            }
        })
        .catch(error => {
            console.error('Error removing reading list from Want to Read:', error);
            CLU.showError('Failed to remove from Want to Read');
        });
}

/**
 * Toggle 'To Read' status for an item
 * @param {string} path - Path to the item
 * @param {string} name - Name of the item
 * @param {string} type - 'file' or 'folder'
 * @param {HTMLElement} button - The button element
 */
function toggleToRead(path, name, type, button) {
    const isMarked = button.classList.contains('marked');
    const method = isMarked ? 'DELETE' : 'POST';
    const icon = button.querySelector('i');

    // Optimistic UI update - change immediately for responsive feel
    if (isMarked) {
        button.classList.remove('marked');
        icon.className = 'bi bi-bookmark-plus';
        button.title = 'Add to To Read';
    } else {
        button.classList.add('marked');
        icon.className = 'bi bi-bookmark';
        button.title = 'Remove from To Read';
    }

    fetch('/api/favorites/to-read', {
        method: method,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: path, type: type })
    })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                // Update global state
                if (isMarked) {
                    window.toReadPaths?.delete(path);
                    CLU.showSuccess(`${name} removed from To Read`);
                } else {
                    window.toReadPaths?.add(path);
                    CLU.showSuccess(`${name} added to To Read`);
                }
            } else {
                // Revert on failure
                if (isMarked) {
                    button.classList.add('marked');
                    icon.className = 'bi bi-bookmark';
                    button.title = 'Remove from To Read';
                } else {
                    button.classList.remove('marked');
                    icon.className = 'bi bi-bookmark-plus';
                    button.title = 'Add to To Read';
                }
                CLU.showError('Failed to update To Read: ' + (data.error || 'Unknown error'));
            }
        })
        .catch(error => {
            // Revert on error
            if (isMarked) {
                button.classList.add('marked');
                icon.className = 'bi bi-bookmark';
                button.title = 'Remove from To Read';
            } else {
                button.classList.remove('marked');
                icon.className = 'bi bi-bookmark-plus';
                button.title = 'Add to To Read';
            }
            console.error('Error toggling To Read:', error);
            CLU.showError('Failed to update To Read');
        });
}

/**
 * Toggle favorite status for a publisher (root-level folder)
 * @param {string} path - Path to the publisher folder
 * @param {string} name - Name of the publisher
 * @param {HTMLElement} button - The favorite button element
 */
function togglePublisherFavorite(path, name, button) {
    const isFavorited = button.classList.contains('favorited');
    const method = isFavorited ? 'DELETE' : 'POST';
    const icon = button.querySelector('i');

    fetch('/api/favorites/publishers', {
        method: method,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: path })
    })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                if (isFavorited) {
                    button.classList.remove('favorited');
                    icon.className = 'bi bi-bookmark-heart';
                    button.title = 'Add to Favorites';
                    // Sync global favoritePaths
                    window.favoritePaths?.delete(path);
                    CLU.showSuccess(`${name} removed from favorites`);
                } else {
                    button.classList.add('favorited');
                    icon.className = 'bi bi-bookmark-heart-fill';
                    button.title = 'Remove from Favorites';
                    // Sync global favoritePaths
                    window.favoritePaths?.add(path);
                    CLU.showSuccess(`${name} added as a favorite`);
                }
            } else {
                CLU.showError('Failed to update favorite: ' + (data.error || 'Unknown error'));
            }
        })
        .catch(error => {
            console.error('Error toggling favorite:', error);
            CLU.showError('Failed to update favorite');
        });
}

/**
 * One delegated click handler for every dashboard swiper card and button.
 *
 * The cards carry their path/name in data-* attributes (escaped with
 * CLU.escapeHtml, so the parser hands back the raw value) and say what a click
 * does in data-dash-action. The nearest action wins, so a button inside a card
 * acts instead of the card, which is what event.stopPropagation() did inline.
 */
function onDashboardClick(event) {
    const el = event.target.closest('[data-dash-action]');
    if (!el || !el.closest('.swiper-slide')) return;
    const d = el.dataset;
    switch (d.dashAction) {
        case 'open-folder':
            loadDirectory(d.path);
            break;
        case 'open-item':
            navigateToItem(d.path, d.type);
            break;
        case 'open-reader':
            openReaderForFile(d.path);
            break;
        case 'open-reading-list':
            window.location.href = CLU.url('/reading-lists/' + encodeURIComponent(d.readingListId));
            break;
        case 'remove-favorite':
            removeFavoriteFromDashboard(d.path, d.name, el);
            break;
        case 'remove-to-read':
            removeFromWantToRead(d.path, d.name, el);
            break;
        case 'remove-reading-list':
            removeReadingListFromWantToRead(Number(d.readingListId), d.name, el);
            break;
        case 'mark-unread':
            markAsUnread(d.path);
            break;
        case 'follow-link':
            // A real <a> inside a card: the browser navigates; matching here
            // only stops the card's own action from firing as well.
            break;
        default:
            return;
    }
    event.stopPropagation();
}
document.addEventListener('click', onDashboardClick);

/**
 * Remove a publisher from favorites via the dashboard swiper
 * @param {string} path - Path to the publisher folder
 * @param {string} name - Name of the publisher
 * @param {HTMLElement} button - The favorite button element
 */
function removeFavoriteFromDashboard(path, name, button) {
    fetch('/api/favorites/publishers', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: path })
    })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                // Remove the slide from swiper
                const slide = button.closest('.swiper-slide');
                if (slide) slide.remove();

                // Sync global favoritePaths
                window.favoritePaths?.delete(path);

                // Update grid item if visible (at root level)
                const gridItem = document.querySelector(`.grid-item[data-path="${CSS.escape(path)}"]`);
                if (gridItem) {
                    const gridFavBtn = gridItem.querySelector('.favorite-button');
                    if (gridFavBtn) {
                        gridFavBtn.classList.remove('favorited');
                        const gridIcon = gridFavBtn.querySelector('i');
                        if (gridIcon) gridIcon.className = 'bi bi-bookmark-heart';
                        gridFavBtn.title = 'Add to Favorites';
                    }
                }

                CLU.showSuccess(`${name} removed from favorites`);
            } else {
                CLU.showError('Failed to remove favorite: ' + (data.error || 'Unknown error'));
            }
        })
        .catch(error => {
            console.error('Error removing favorite:', error);
            CLU.showError('Failed to remove favorite');
        });
}

/**
 * Generate a fanned stack thumbnail for a folder
 * @param {string} folderPath - Path to the folder
 * @param {string} folderName - Name of the folder
 */
function generateFolderThumbnail(folderPath, folderName) {
    // Show progress indicator
    CLU.showProgressIndicator();
    const progressText = document.getElementById('progress-text');
    if (progressText) {
        progressText.textContent = `Generating thumbnail for ${folderName}...`;
    }

    // Call the generate thumbnail API
    fetch('/api/generate-folder-thumbnail', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ folder_path: folderPath })
    })
        .then(response => response.json())
        .then(data => {
            CLU.hideProgressIndicator();

            if (data.success) {
                CLU.showSuccess('Folder thumbnail generated successfully');

                // Update just this folder's thumbnail without full page reload
                setFolderTileImage(folderPath, data.thumbnail_url);
            } else {
                CLU.showError('Error generating thumbnail: ' + (data.error || 'Unknown error'));
            }
        })
        .catch(error => {
            console.error('Error:', error);
            CLU.hideProgressIndicator();
            CLU.showError('An error occurred while generating the thumbnail.');
        });
}

/**
 * Point a folder's grid tile at new art, without reloading the page.
 * The server names the art (it lives in the cache volume, not the folder --
 * #720), and its v= changes with every write, so the browser cannot keep
 * showing the old image.
 * @param {string} folderPath - Path to the folder
 * @param {string} url - The art URL the server returned
 */
function setFolderTileImage(folderPath, url) {
    if (!url) return;
    const gridItem = document.querySelector(`[data-path="${CSS.escape(folderPath)}"]`);
    if (!gridItem) return;
    const container = gridItem.querySelector('.thumbnail-container');
    const img = gridItem.querySelector('.thumbnail');
    const iconOverlay = gridItem.querySelector('.icon-overlay');
    if (img && container) {
        img.src = url;
        img.style.display = 'block';
        gridItem.classList.add('has-thumbnail');
        container.classList.add('has-thumbnail');
        if (iconOverlay) {
            iconOverlay.style.display = 'none';
        }
    }
}

// ---------------------------------------------------------------------------
// Custom cover picker (clu-custom-covers). Routes: /api/custom-covers/*.
// Previews are proxied by the server; the browser never talks to GitHub.
// ---------------------------------------------------------------------------

let customCoverFolder = null;
let customCoverSearchTimer = null;
// Paging state for the grid. `token` is bumped by every new search, so a page
// that arrives after the user has typed something else is dropped.
const CUSTOM_COVER_PAGE_SIZE = 12;  // publishers per page (1-3 images each)
let customCoverPaging = { token: 0, query: '', nextOffset: null, loading: false, skip: null };
let customCoverObserver = null;

/**
 * Open the picker for one folder, showing the publisher it is named after.
 * @param {string} folderPath - Path to the folder
 * @param {string} folderName - Name of the folder
 */
function openCustomCoverModal(folderPath, folderName) {
    const modalEl = document.getElementById('customCoverModal');
    if (!modalEl) return;
    customCoverFolder = { path: folderPath, name: folderName };

    document.getElementById('customCoverFolderName').textContent = folderName ? `— ${folderName}` : '';
    const search = document.getElementById('customCoverSearch');
    search.value = '';
    search.oninput = () => {
        clearTimeout(customCoverSearchTimer);
        customCoverSearchTimer = setTimeout(() => searchCustomCovers(search.value), 300);
    };

    customCoverPaging.token++;
    renderCustomCoverMessage('Loading custom covers…', 'bi-hourglass-split');
    bootstrap.Modal.getOrCreateInstance(modalEl).show();

    const token = customCoverPaging.token;
    fetch(`/api/custom-covers/match?folder=${encodeURIComponent(folderPath)}`)
        .then(r => r.json().then(data => ({ ok: r.ok, data })))
        .then(({ ok, data }) => {
            if (token !== customCoverPaging.token) return;
            if (!ok || !data.available) {
                renderCustomCoverMessage(data.error || 'Custom covers are unavailable.', 'bi-cloud-slash');
                return;
            }
            if (data.match) {
                // The named publisher first, then every other one below it.
                searchCustomCovers('', null, data.match);
            } else {
                searchCustomCovers('', `No publisher named “${data.folder_name}” in the repository. Pick any cover below, or search.`);
            }
        })
        .catch(() => renderCustomCoverMessage('Custom covers are unavailable.', 'bi-cloud-slash'));
}

/**
 * Start a new grid for a search; further pages load as the user scrolls.
 * @param {string} query - Search text ('' lists every publisher)
 * @param {string} [note] - Optional line shown above the grid
 * @param {Object} [first] - A publisher to show first (the folder's match)
 */
function searchCustomCovers(query, note, first) {
    customCoverPaging = {
        token: customCoverPaging.token + 1,
        query: query || '',
        nextOffset: 0,
        loading: false,
        skip: first ? first.name : null,
    };

    const results = document.getElementById('customCoverResults');
    results.innerHTML = `
        ${note ? `<p class="text-muted small">${CLU.escapeHtml(note)}</p>` : ''}
        <div class="row row-cols-3 row-cols-sm-4 row-cols-md-6 g-2" id="customCoverGrid"></div>
        <div id="customCoverSentinel" class="text-center text-muted small py-3"></div>`;

    if (first) appendCustomCoverPublishers([first]);
    observeCustomCoverSentinel();
    loadMoreCustomCovers();
}

/** Watch the end of the grid; when it scrolls into view, load the next page. */
function observeCustomCoverSentinel() {
    if (customCoverObserver) customCoverObserver.disconnect();
    const sentinel = document.getElementById('customCoverSentinel');
    if (!sentinel) return;
    customCoverObserver = new IntersectionObserver(entries => {
        if (entries.some(e => e.isIntersecting)) loadMoreCustomCovers();
    }, {
        // The modal body is what scrolls (modal-dialog-scrollable).
        root: document.querySelector('#customCoverModal .modal-body'),
        rootMargin: '0px 0px 300px 0px',
    });
    customCoverObserver.observe(sentinel);
}

/** Fetch and append the next page of the current search, if there is one. */
function loadMoreCustomCovers() {
    const paging = customCoverPaging;
    if (paging.loading || paging.nextOffset === null) return;
    paging.loading = true;
    const token = paging.token;
    const sentinel = document.getElementById('customCoverSentinel');
    if (sentinel) sentinel.textContent = 'Loading…';

    const params = new URLSearchParams({
        q: paging.query, offset: paging.nextOffset, limit: CUSTOM_COVER_PAGE_SIZE,
    });
    fetch(`/api/custom-covers/search?${params}`)
        .then(r => r.json().then(data => ({ ok: r.ok, data })))
        .then(({ ok, data }) => {
            if (token !== customCoverPaging.token) return;  // superseded
            paging.loading = false;
            if (!ok || !data.available) {
                renderCustomCoverMessage(data.error || 'Custom covers are unavailable.', 'bi-cloud-slash');
                return;
            }
            paging.nextOffset = data.next_offset;
            const grid = document.getElementById('customCoverGrid');
            if (data.total === 0 && grid && !grid.children.length) {
                renderCustomCoverMessage(`No publishers match “${paging.query}”.`, 'bi-search');
                return;
            }
            appendCustomCoverPublishers(data.publishers.filter(p => p.name !== paging.skip));
            const s = document.getElementById('customCoverSentinel');
            if (s) s.textContent = '';
            // A page that does not fill the view never scrolls the sentinel
            // in again, so keep loading until it does (or the list ends).
            if (paging.nextOffset !== null && s && customCoverSentinelVisible(s)) {
                loadMoreCustomCovers();
            }
        })
        .catch(() => {
            if (token !== customCoverPaging.token) return;
            paging.loading = false;
            const s = document.getElementById('customCoverSentinel');
            if (s) s.textContent = 'Could not load more covers.';
        });
}

function customCoverSentinelVisible(sentinel) {
    const body = document.querySelector('#customCoverModal .modal-body');
    if (!body) return false;
    return sentinel.getBoundingClientRect().top < body.getBoundingClientRect().bottom + 300;
}

function renderCustomCoverMessage(message, icon) {
    if (customCoverObserver) customCoverObserver.disconnect();
    const results = document.getElementById('customCoverResults');
    results.replaceChildren(CLU.emptyState({ icon: icon, title: message, compact: true }));
}

/**
 * Append each publisher's images to the grid as tiles, across then down.
 * Clicking a tile applies it.
 * @param {Array} publishers - [{name, covers: [path], headers: [path]}]
 */
function appendCustomCoverPublishers(publishers) {
    const grid = document.getElementById('customCoverGrid');
    if (!grid) return;
    const tile = (pub, path, kind) => `
        <div class="col">
            <button type="button" class="btn btn-outline-secondary p-1 w-100 h-100 custom-cover-pick"
                data-path="${CLU.escapeHtml(path)}"
                title="${CLU.escapeHtml(pub.name)}: use as ${kind === 'header' ? 'header banner' : 'cover'}">
                <img src="/api/custom-covers/preview?path=${encodeURIComponent(path)}" loading="lazy"
                    alt="${CLU.escapeHtml(path.split('/').pop())}" class="w-100 rounded"
                    style="aspect-ratio:2/3;object-fit:${kind === 'header' ? 'contain' : 'cover'}">
                <small class="d-block text-truncate mt-1">${CLU.escapeHtml(pub.name)}</small>
                ${kind === 'header' ? '<span class="badge text-bg-secondary">Header</span>' : ''}
            </button>
        </div>`;

    const html = publishers.map(pub =>
        pub.covers.map(p => tile(pub, p, 'folder')).join('')
        + pub.headers.map(p => tile(pub, p, 'header')).join('')
    ).join('');
    grid.insertAdjacentHTML('beforeend', html);
    grid.querySelectorAll('.custom-cover-pick:not([data-bound])').forEach(btn => {
        btn.setAttribute('data-bound', '1');
        btn.onclick = () => applyCustomCover(btn.getAttribute('data-path'), btn);
    });
}

/**
 * Store one repository image as the folder's cover or header.
 * @param {string} path - Repository path of the image
 * @param {HTMLElement} btn - The card that was clicked
 */
function applyCustomCover(path, btn) {
    if (!customCoverFolder) return;
    const folder = customCoverFolder;
    btn.disabled = true;

    fetch('/api/custom-covers/apply', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ folder: folder.path, path: path })
    })
        .then(r => r.json().then(data => ({ ok: r.ok, data })))
        .then(({ ok, data }) => {
            btn.disabled = false;
            if (!ok || !data.success) {
                CLU.showError('Could not apply the cover: ' + (data.error || 'Unknown error'));
                return;
            }
            const modalEl = document.getElementById('customCoverModal');
            bootstrap.Modal.getOrCreateInstance(modalEl).hide();
            if (data.kind === 'header') {
                CLU.showSuccess(`Header banner set for ${folder.name}`);
                if (currentPath === folder.path) refreshCurrentView(true);
            } else {
                CLU.showSuccess(`Custom cover set for ${folder.name}`);
                setFolderTileImage(folder.path, data.url);
            }
        })
        .catch(() => {
            btn.disabled = false;
            CLU.showError('Could not apply the cover.');
        });
}

/**
 * Check for missing files in a folder
 * @param {string} folderPath - Path to the folder
 * @param {string} folderName - Name of the folder
 */
function checkMissingFiles(folderPath, folderName) {
    // Show progress indicator
    CLU.showProgressIndicator();
    const progressText = document.getElementById('progress-text');
    if (progressText) {
        progressText.textContent = `Checking for missing files in ${folderName}...`;
    }

    // Call the missing file check API
    fetch('/api/check-missing-files', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ folder_path: folderPath })
    })
        .then(response => response.json())
        .then(data => {
            CLU.hideProgressIndicator();

            if (data.success) {
                // Show modal with results
                showMissingFileCheckModal(data);
                // Refresh the view (preserve page)
                refreshCurrentView(true);
            } else {
                CLU.showError('Error checking missing files: ' + (data.error || 'Unknown error'));
            }
        })
        .catch(error => {
            console.error('Error:', error);
            CLU.hideProgressIndicator();
            CLU.showError('An error occurred while checking for missing files.');
        });
}

/**
 * Scan a directory recursively and update the file index
 * @param {string} folderPath - Path to the folder to scan
 * @param {string} folderName - Name of the folder
 */
function scanDirectory(folderPath, folderName) {
    // Show progress indicator
    CLU.showProgressIndicator();
    const progressText = document.getElementById('progress-text');
    if (progressText) {
        progressText.textContent = `Scanning files in ${folderName}...`;
    }

    // Call the scan directory API
    fetch('/api/scan-directory', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: folderPath })
    })
        .then(response => response.json())
        .then(data => {
            CLU.hideProgressIndicator();

            if (data.success) {
                CLU.showSuccess(data.message || `Scanned ${folderName} successfully`);
                // Refresh the view to show updated results
                refreshCurrentView(true);
            } else {
                CLU.showError('Error scanning directory: ' + (data.error || 'Unknown error'));
            }
        })
        .catch(error => {
            console.error('Error:', error);
            CLU.hideProgressIndicator();
            CLU.showError('An error occurred while scanning the directory.');
        });
}

/**
 * Pin or unpin a comic as its folder's cover.
 *
 * The pin is honoured by every thumbnail style, not just Single Image: it is
 * the whole image in Single, the front card in Fanned/Cascade and the top-left
 * tile in the Mosaic. The server rebuilds the art before replying, so by the
 * time this resolves the new art is already in the cache.
 *
 * @param {string} comicPath - Path to the comic file
 * @param {boolean} isPinned - Whether this comic is the folder's current pin
 */
function toggleFolderPin(comicPath, isPinned) {
    const endpoint = isPinned
        ? '/api/folder-thumbnail/unpin'
        : '/api/folder-thumbnail/pin';

    CLU.showProgressIndicator();
    const progressText = document.getElementById('progress-text');
    if (progressText) {
        progressText.textContent = isPinned
            ? 'Restoring automatic folder thumbnail...'
            : 'Setting folder thumbnail...';
    }

    fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ comic_path: comicPath })
    })
        .then(response => response.json())
        .then(data => {
            CLU.hideProgressIndicator();

            if (!data.success) {
                CLU.showError('Error: ' + (data.error || 'Unknown error'));
                return;
            }

            pinnedCover = isPinned ? null : comicPath;
            CLU.showSuccess(isPinned
                ? 'Folder thumbnail reset to automatic'
                : 'Folder thumbnail updated');

            // The folder card usually isn't on screen (we're inside the folder),
            // so patch it only if it happens to be, and always re-render so the
            // menu labels pick up the new pin.
            if (data.thumbnail_url) {
                const gridItem = document.querySelector(`[data-path="${CSS.escape(data.folder_path)}"]`);
                const img = gridItem && gridItem.querySelector('.thumbnail');
                if (img) {
                    img.src = `${data.thumbnail_url}&t=${Date.now()}`;
                    img.style.display = 'block';
                }
            }
            renderPage();
        })
        .catch(error => {
            console.error('Error:', error);
            CLU.hideProgressIndicator();
            CLU.showError('An error occurred while updating the folder thumbnail.');
        });
}

/**
 * Generate missing thumbnails for all subfolders in a root folder
 * @param {string} folderPath - Path to the root folder
 * @param {string} folderName - Name of the folder
 */
function generateAllMissingThumbnails(folderPath, folderName) {
    startThumbnailSweep('/api/generate-all-missing-thumbnails', folderPath,
        `Generating missing thumbnails in ${folderName}`);
}

/**
 * Ask before rebuilding every folder image under a root.
 *
 * Destructive: it deletes whatever art is there, including images the user
 * uploaded themselves, so it never fires straight off the menu click.
 * @param {string} folderPath - Path to the root folder
 * @param {string} folderName - Name of the folder
 */
function confirmRegenerateAllThumbnails(folderPath, folderName) {
    const modalEl = document.getElementById('regenerateThumbnailsModal');
    if (!modalEl) return;

    const scope = document.getElementById('regenerateThumbnailsScope');
    if (scope) scope.textContent = `every folder inside ${folderName}`;
    const keepScope = document.getElementById('regenerateThumbnailsKeepScope');
    if (keepScope) keepScope.textContent = folderName;

    const confirmBtn = document.getElementById('confirmRegenerateThumbnailsBtn');
    if (confirmBtn) {
        // Reassigned rather than added: the button is shared by every folder,
        // so a listener per invocation would fan out one request per open.
        confirmBtn.onclick = () => {
            bootstrap.Modal.getOrCreateInstance(modalEl).hide();
            startThumbnailSweep('/api/regenerate-all-thumbnails', folderPath,
                `Regenerating all thumbnails in ${folderName}`);
        };
    }

    bootstrap.Modal.getOrCreateInstance(modalEl).show();
}

/**
 * Kick off a background thumbnail sweep and follow it to completion.
 *
 * Both sweeps walk the whole tree server-side, which outlasts the request
 * timeout on a real library, so the endpoint returns an operation id and the
 * work is tracked through /api/operations instead.
 *
 * @param {string} endpoint - Sweep endpoint to POST to
 * @param {string} folderPath - Root to sweep
 * @param {string} label - Human-readable description for progress/toasts
 */
function startThumbnailSweep(endpoint, folderPath, label) {
    CLU.showProgressIndicator();
    const progressText = document.getElementById('progress-text');
    if (progressText) progressText.textContent = `${label}...`;

    fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: folderPath })
    })
        .then(response => response.json())
        .then(data => {
            if (!data.success) {
                CLU.hideProgressIndicator();
                CLU.showError('Error: ' + (data.error || 'Unknown error'));
                return;
            }

            if (!data.operation_id) {
                CLU.hideProgressIndicator();
                CLU.showSuccess(data.message || 'Nothing to do');
                return;
            }

            waitForThumbnailSweep(data.operation_id, label);
        })
        .catch(error => {
            console.error('Error:', error);
            CLU.hideProgressIndicator();
            CLU.showError('An error occurred while starting the thumbnail sweep.');
        });
}

// Poll the sweep's op until it finishes, then refresh the grid.
// Uses the guarded poller so a slow response can't pile up in-flight fetches.
// /api/operation/<id>, never /api/operations: that one clears the header's
// pending notifications, so only base.html may poll it.
function waitForThumbnailSweep(opId, label) {
    const progressText = document.getElementById('progress-text');

    const interval = CLU.startPoll(signal => {
        return fetch('/api/operation/' + encodeURIComponent(opId), { signal })
            .then(r => r.json())
            .then(data => {
                const op = data.operation || null;

                // A finished op is pruned from the registry after a short TTL,
                // so a missing op means done, not lost.
                if (op && op.status === 'running') {
                    if (progressText && op.total) {
                        progressText.textContent =
                            `${label}... ${op.current}/${op.total}`;
                    }
                    return;
                }

                clearInterval(interval);
                CLU.hideProgressIndicator();

                if (op && op.status === 'error') {
                    CLU.showError(`${label} failed`);
                } else {
                    CLU.showSuccess(`${label} complete`);
                }
                refreshCurrentView(true);
            });
    }, 2000);

    // Safety net: a library big enough to outlast this has bigger problems, and
    // an interval left running forever would keep hitting the server.
    setTimeout(() => clearInterval(interval), 3600000);
}

/**
 * Show the missing file check results modal
 * @param {Object} data - The response data from the API
 */
function showMissingFileCheckModal(data) {
    // Update summary
    const summaryEl = document.getElementById('missingFileCheckSummary');
    if (summaryEl) {
        summaryEl.textContent = data.summary || 'Check complete.';
    }

    // Update file path
    const pathEl = document.getElementById('missingFileCheckPath');
    if (pathEl) {
        pathEl.textContent = data.relative_missing_file || 'missing.txt';
    }

    // Update file link
    const linkEl = document.getElementById('missingFileCheckLink');
    if (linkEl) {
        // Create a link to download/view the missing.txt file
        linkEl.href = `/api/download?path=${encodeURIComponent(data.missing_file)}`;
    }

    // Show the modal
    const modal = new bootstrap.Modal(document.getElementById('missingFileCheckModal'));
    modal.show();
}

// (duplicate formatFileSize removed — now provided by CLU.formatFileSize via wrapper above)

// ============================================================================
// CBZ INFO MODAL FUNCTIONALITY
// ============================================================================

// CBZ info – contract setup, adapts arguments for CLU.showCBZInfo
function showCBZInfo(filePath, fileName) {
    window._cluCbzInfo = {
        // Metadata typed into the info modal gives the file a ComicInfo.xml,
        // so it leaves the Missing XML list and loses its "no XML" badge now,
        // not on the next reload.
        onMetadataSaved: function (path) {
            if (isMissingXmlMode) {
                const index = allItems.findIndex(i => i.path === path);
                if (index !== -1) allItems.splice(index, 1);
                clampCurrentPage();
            } else {
                const item = allItems.find(i => i.path === path);
                if (item) item.hasComicinfo = 1;
            }
            renderPage();
        }
    };
    CLU.showCBZInfo(filePath, fileName);
}

// ============================================================================
// TEXT FILE VIEWER FUNCTIONALITY
// ============================================================================

/**
 * Open text file viewer modal
 * @param {string} filePath - Path to the text file
 * @param {string} fileName - Name of the file
 */
function openTextFileViewer(filePath, fileName) {
    const modalElement = document.getElementById('textFileViewerModal');
    const fileNameEl = document.getElementById('textFileName');
    const content = document.getElementById('textFileContent');

    // Set file name
    fileNameEl.textContent = fileName;

    // Reset content to loading state
    content.innerHTML = `
        <div class="text-center">
            <div class="spinner-border" role="status">
                <span class="visually-hidden">Loading...</span>
            </div>
            <p class="mt-2">Loading text file...</p>
        </div>
    `;

    // Show modal
    const modal = new bootstrap.Modal(modalElement);
    modal.show();

    // Fetch text file content
    fetch(`/api/read-text-file?path=${encodeURIComponent(filePath)}`)
        .then(response => {
            if (!response.ok) {
                throw new Error('Failed to load text file');
            }
            return response.text();
        })
        .then(textContent => {
            // Display the text content
            content.innerHTML = `<pre>${CLU.escapeHtml(textContent)}</pre>`;
        })
        .catch(err => {
            content.innerHTML = `
                <div class="alert alert-danger">
                    <i class="bi bi-exclamation-triangle"></i> Error loading text file: ${err.message}
                </div>
            `;
        });
}

/**
 * Escape HTML to prevent XSS
 * Contract setup wrapper for CLU streaming module
 */

/**
 * Setup drag and drop zone for a folder
 * @param {HTMLElement} folderElement - The folder grid item element
 * @param {string} folderPath - The path to the folder
 */
function setupFolderDropZone(folderElement, folderPath) {
    // Prevent default drag behaviors
    ['dragenter', 'dragover', 'dragleave', 'drop'].forEach(eventName => {
        folderElement.addEventListener(eventName, preventDefaults, false);
    });

    function preventDefaults(e) {
        e.preventDefault();
        e.stopPropagation();
    }

    // Highlight drop zone when dragging over it
    ['dragenter', 'dragover'].forEach(eventName => {
        folderElement.addEventListener(eventName, () => {
            folderElement.classList.add('drag-over');
        }, false);
    });

    ['dragleave', 'drop'].forEach(eventName => {
        folderElement.addEventListener(eventName, () => {
            folderElement.classList.remove('drag-over');
        }, false);
    });

    // Handle dropped files
    folderElement.addEventListener('drop', (e) => {
        const dt = e.dataTransfer;
        const files = dt.files;

        if (files.length > 0) {
            handleFileUpload(files, folderPath);
        }
    }, false);
}

/**
 * Handle file upload to a folder
 * @param {FileList} files - The files to upload
 * @param {string} targetPath - The target folder path
 */
function handleFileUpload(files, targetPath) {
    // Validate file types
    const allowedExtensions = ['.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.cbz', '.cbr'];
    const validFiles = [];
    const invalidFiles = [];

    Array.from(files).forEach(file => {
        const fileName = file.name.toLowerCase();
        const isValid = allowedExtensions.some(ext => fileName.endsWith(ext));

        if (isValid) {
            validFiles.push(file);
        } else {
            invalidFiles.push(file.name);
        }
    });

    // Show error if no valid files
    if (validFiles.length === 0) {
        CLU.showError(`No valid files to upload. Allowed types: ${allowedExtensions.join(', ')}`);
        if (invalidFiles.length > 0) {
            CLU.showError(`Skipped files: ${invalidFiles.join(', ')}`);
        }
        return;
    }

    // Prepare form data
    const formData = new FormData();
    formData.append('target_dir', targetPath);
    // folder.* / header.* / overlay.png dropped on a folder become its art,
    // stored in the cache volume rather than written into the library (#720).
    formData.append('folder_art', '1');

    validFiles.forEach(file => {
        formData.append('files', file);
    });

    // Show loading indicator
    showUploadProgress(validFiles.length);

    // Upload files
    fetch('/upload-to-folder', {
        method: 'POST',
        body: formData
    })
        .then(response => response.json())
        .then(data => {
            hideUploadProgress();

            if (data.success) {
                let message = `Successfully uploaded ${data.total_uploaded} file(s)`;

                if (data.total_skipped > 0) {
                    message += `, skipped ${data.total_skipped} file(s)`;
                }

                if (data.total_errors > 0) {
                    message += `, ${data.total_errors} error(s)`;
                }

                CLU.showSuccess(message);

                // Show details if there are skipped files or errors
                if (data.skipped.length > 0) {
                    console.log('Skipped files:', data.skipped);
                }

                if (data.errors.length > 0) {
                    console.error('Upload errors:', data.errors);
                    CLU.showError(`Errors: ${data.errors.map(e => e.name).join(', ')}`);
                }

                // Refresh the current view if we're in the same directory
                // (preserve current page) -- or if the drop changed a folder's
                // art, since that folder's tile is drawn in this view.
                const changedArt = (data.uploaded || []).some(u => u.stored === 'cache');
                if (changedArt || currentPath === targetPath || currentPath === '') {
                    refreshCurrentView(true);
                }
            } else {
                CLU.showError('Upload failed: ' + (data.error || 'Unknown error'));
            }
        })
        .catch(error => {
            hideUploadProgress();
            console.error('Upload error:', error);
            CLU.showError('Upload failed: ' + error.message);
        });
}

/**
 * Show upload progress indicator
 * @param {number} fileCount - Number of files being uploaded
 */
function showUploadProgress(fileCount) {
    const container = document.createElement('div');
    container.id = 'upload-progress-indicator';
    container.className = 'alert alert-info position-fixed bottom-0 end-0 m-3';
    container.style.zIndex = '9999';
    container.innerHTML = `
        <div class="d-flex align-items-center">
            <div class="spinner-border spinner-border-sm me-2" role="status">
                <span class="visually-hidden">Uploading...</span>
            </div>
            <div>Uploading ${fileCount} file(s)...</div>
        </div>
    `;
    document.body.appendChild(container);
}

/**
 * Hide upload progress indicator
 */
function hideUploadProgress() {
    const indicator = document.getElementById('upload-progress-indicator');
    if (indicator) {
        indicator.remove();
    }
}

// (duplicate showSuccess removed — now provided by CLU.showSuccess via wrapper above)

/**
 * Refresh the current view
 * @param {boolean} preservePage - If true, keep current page. If false, reset to page 1 (default).
 */
function refreshCurrentView(preservePage = false, forceRefresh = false) {
    if (isRecentlyAddedMode) {
        loadRecentlyAdded(preservePage);
    } else if (isOnTheStackMode) {
        loadOnTheStack(preservePage);
    } else if (isMissingXmlMode) {
        loadMissingXml(preservePage);
    } else if (isAllBooksMode) {
        loadAllBooks(preservePage);
    } else {
        loadDirectory(currentPath, preservePage, forceRefresh);
    }
}

/**
 * Show a toast notification with title, message, and type
 * Contract setup wrapper for CLU streaming module
 */

