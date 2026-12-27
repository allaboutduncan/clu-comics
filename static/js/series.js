/**
 * Series page JavaScript - handles directory browsing and series mapping
 */

// Global state
let modalDirectoryData = null;
let currentModalFilter = 'all';
let currentPath = (typeof defaultLibraryPath !== 'undefined') ? defaultLibraryPath : '/data';

/**
 * Open the directory mapping modal
 */
function openMappingModal() {
    let startPath = null;

    if (currentMappedPath) {
        const lastSlash = currentMappedPath.lastIndexOf('/');
        if (lastSlash > 0) {
            startPath = currentMappedPath.substring(0, lastSlash);
        }
    }

    if (!startPath) {
        // Use selected library from Subscribe dropdown, or default library
        const select = document.getElementById('subscribeLibrary');
        if (select) {
            startPath = select.value;
        } else {
            startPath = (typeof defaultLibraryPath !== 'undefined') ? defaultLibraryPath : '/data';
        }
    }

    initLibraryRoots();
    loadDirectories(startPath);
    const modal = new bootstrap.Modal(document.getElementById('directoryModal'));
    modal.show();
}

/**
 * Initialize library root quick-jump buttons in the directory modal
 */
function initLibraryRoots() {
    if (typeof libraries === 'undefined' || libraries.length <= 1) return;

    const bar = document.getElementById('library-roots-bar');
    const btnGroup = document.getElementById('library-roots-buttons');
    if (!bar || !btnGroup) return;

    bar.style.display = 'flex';
    bar.classList.add('align-items-center');
    btnGroup.innerHTML = libraries.map(lib =>
        `<button type="button" class="btn btn-outline-info" data-path="${CLU.escapeHtml(lib.path)}" onclick="loadDirectories(this.dataset.path)">${CLU.escapeHtml(lib.name)}</button>`
    ).join('');
}

/**
 * Load directories from server
 */
function loadDirectories(path) {
    if (!path) path = (typeof defaultLibraryPath !== 'undefined') ? defaultLibraryPath : '/data';
    currentPath = path;

    const directoryList = document.getElementById('directory-list');
    directoryList.innerHTML = '<li class="list-group-item text-center text-muted"><span class="spinner-border spinner-border-sm me-2"></span>Loading...</li>';

    fetch(`/list-directories?path=${encodeURIComponent(path)}`)
        .then(response => response.json())
        .then(data => {
            modalDirectoryData = data;
            currentModalFilter = 'all';

            updateFilterBar(data.directories);
            renderDirectoryList(data, currentModalFilter);

            // Update path display
            document.getElementById('current-path-display').textContent = data.current_path;
        })
        .catch(error => {
            console.error('Error fetching directories:', error);
            directoryList.innerHTML = '<li class="list-group-item text-danger">Error loading directories</li>';
        });
}

/**
 * Draw the A-Z bar (CLU.letterBar: a second click on the selected letter goes
 * back to All). Same name as files.js's updateFilterBar(panel, dirs), which
 * this page also loads: this one, loaded later, is the one that runs here.
 */
function updateFilterBar(directories) {
    const bar = document.querySelector('#directory-filter .clu-letter-bar');
    if (!bar) return;

    CLU.letterBar(bar, {
        // CLU.sortLetters (inside letterBar) buckets each first character.
        letters: (directories || []).map(dir => dir.charAt(0)),
        active: currentModalFilter === 'all' ? '' : currentModalFilter,
        onChange: value => {
            currentModalFilter = value || 'all';
            renderDirectoryList(modalDirectoryData, currentModalFilter);
        }
    });
}

/**
 * Render the directory list
 */
function renderDirectoryList(data, filter) {
    const directoryList = document.getElementById('directory-list');
    directoryList.innerHTML = '';

    // Add "Go Back" option if there's a parent
    if (data.parent) {
        const backItem = document.createElement('li');
        backItem.className = 'list-group-item list-group-item-action d-flex align-items-center';
        backItem.style.cursor = 'pointer';
        backItem.innerHTML = '<i class="bi bi-arrow-left me-2 text-muted"></i><span class="text-muted">.. (Go Back)</span>';
        backItem.onclick = () => loadDirectories(data.parent);
        directoryList.appendChild(backItem);
    }

    // Filter directories
    let filteredDirs = data.directories || [];
    if (filter !== 'all') {
        if (filter === '#') {
            filteredDirs = filteredDirs.filter(dir => {
                const firstChar = dir.charAt(0).toUpperCase();
                return !(firstChar >= 'A' && firstChar <= 'Z');
            });
        } else {
            filteredDirs = filteredDirs.filter(dir => dir.charAt(0).toUpperCase() === filter);
        }
    }

    // Sort directories
    filteredDirs.sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }));

    // Render directories
    filteredDirs.forEach(dir => {
        const item = document.createElement('li');
        item.className = 'list-group-item list-group-item-action d-flex justify-content-between align-items-center';

        // Left side - navigate into directory
        const leftDiv = document.createElement('div');
        leftDiv.className = 'd-flex align-items-center flex-grow-1';
        leftDiv.style.cursor = 'pointer';
        leftDiv.innerHTML = `<i class="bi bi-folder-fill me-2 text-warning"></i><span>${dir}</span>`;
        leftDiv.onclick = () => loadDirectories(data.current_path + '/' + dir);

        // Right side - select this directory
        const selectBtn = document.createElement('button');
        selectBtn.className = 'btn btn-sm btn-outline-success';
        selectBtn.innerHTML = '<i class="bi bi-check-lg"></i>';
        selectBtn.title = 'Select this folder';
        selectBtn.setAttribute('aria-label', selectBtn.title);
        selectBtn.onclick = (e) => {
            e.stopPropagation();
            selectDirectory(data.current_path + '/' + dir);
        };

        item.appendChild(leftDiv);
        item.appendChild(selectBtn);
        directoryList.appendChild(item);
    });

    // Show message if no directories
    if (filteredDirs.length === 0 && !data.parent) {
        const emptyItem = document.createElement('li');
        emptyItem.className = 'list-group-item text-muted text-center';
        emptyItem.textContent = 'No directories found';
        directoryList.appendChild(emptyItem);
    }
}

/**
 * Select the current directory (from modal footer button)
 */
function selectCurrentDirectory() {
    selectDirectory(currentPath);
}

/**
 * Select a directory and save the mapping
 */
function selectDirectory(path, replaceMetadata) {
    if (!seriesData || !seriesData.id) {
        console.error('No series data available');
        CLU.toast('Error: Series data not available', 'error');
        return;
    }

    // Show loading state
    const modal = bootstrap.Modal.getInstance(document.getElementById('directoryModal'));
    const selectBtn = document.querySelector('#directoryModal .modal-footer .btn-primary');
    const originalText = selectBtn.innerHTML;
    selectBtn.disabled = true;
    selectBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Saving...';

    // Save mapping via API
    fetch(`/api/series/${seriesData.id}/map`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
            mapped_path: path,
            series: seriesData,
            replace_metadata: !!replaceMetadata
        })
    })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                // Update UI
                document.getElementById('mapped-path-display').innerHTML =
                    `<span class="text-success"><i class="bi bi-check-circle me-1"></i>${path}</span>`;

                // Update the button text and add remove/refresh buttons if not present
                const mappingCard = document.querySelector('#mapping .card-body');
                const buttonsDiv = mappingCard.querySelector('.d-flex.gap-2');

                // Check if remove button exists, if not add it
                if (!buttonsDiv.querySelector('.btn-outline-danger')) {
                    const removeBtn = document.createElement('button');
                    removeBtn.className = 'btn btn-outline-danger';
                    removeBtn.innerHTML = '<i class="bi bi-x-circle me-1"></i>Remove';
                    removeBtn.onclick = removeMappingConfirm;
                    buttonsDiv.insertBefore(removeBtn, buttonsDiv.firstChild);
                }

                // Update map button text
                const mapBtn = buttonsDiv.querySelector('.btn-outline-primary');
                mapBtn.innerHTML = '<i class="bi bi-folder-symlink me-1"></i>Change Location';

                // Check if refresh button exists, if not add it
                if (!buttonsDiv.querySelector('#refresh-btn')) {
                    const refreshBtn = document.createElement('button');
                    refreshBtn.className = 'btn btn-outline-success';
                    refreshBtn.id = 'refresh-btn';
                    refreshBtn.innerHTML = '<i class="bi bi-arrow-clockwise me-1"></i>Refresh';
                    refreshBtn.onclick = refreshCollectionStatus;
                    buttonsDiv.appendChild(refreshBtn);
                }

                // Close modal
                modal.hide();

                // Automatically check collection status
                setTimeout(() => refreshCollectionStatus(), 300);
            } else if (data.can_replace) {
                // The folder's cvinfo/series.json name another series and no
                // series is mapped to it (#917): a question, never a default.
                // Not returned, so the button is restored before the answer.
                CLU.confirm({
                    title: 'Replace folder metadata',
                    message: data.error + '.',
                    detail: 'No series is mapped to this folder. Mapping this series to it ' +
                        'rewrites those files for this series. The comics in the folder are not changed.',
                    confirmText: 'Replace and map'
                }).then(ok => { if (ok) selectDirectory(path, true); });
            } else {
                CLU.toast('Failed to save mapping: ' + (data.error || 'Unknown error'), 'error');
            }
        })
        .catch(error => {
            console.error('Error saving mapping:', error);
            CLU.toast('Error saving mapping: ' + error.message, 'error');
        })
        .finally(() => {
            selectBtn.disabled = false;
            selectBtn.innerHTML = originalText;
        });
}

/**
 * Confirm removal of mapping
 */
async function removeMappingConfirm() {
    const ok = await CLU.confirm({
        title: 'Remove mapping',
        message: 'Remove the collection mapping for this series?',
        confirmText: 'Remove mapping'
    });
    if (!ok) return;

    if (!seriesData || !seriesData.id) {
        console.error('No series data available');
        return;
    }

    fetch(`/api/series/${seriesData.id}/mapping`, {
        method: 'DELETE'
    })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                // Update UI
                document.getElementById('mapped-path-display').innerHTML =
                    '<span class="text-muted">Not mapped to local collection</span>';

                // Remove the remove button
                const mappingCard = document.querySelector('#mapping .card-body');
                const buttonsDiv = mappingCard.querySelector('.d-flex.gap-2');
                const removeBtn = buttonsDiv.querySelector('.btn-outline-danger');
                if (removeBtn) {
                    removeBtn.remove();
                }

                // Update map button text
                const mapBtn = buttonsDiv.querySelector('.btn-outline-primary');
                mapBtn.innerHTML = '<i class="bi bi-folder-symlink me-1"></i>Map Location';
            } else {
                CLU.toast('Failed to remove mapping: ' + (data.error || 'Unknown error'), 'error');
            }
        })
        .catch(error => {
            console.error('Error removing mapping:', error);
            CLU.toast('Error removing mapping: ' + error.message, 'error');
        });
}


/**
 * Sync series data from Metron API
 */
function syncSeries() {
    if (!seriesData || !seriesData.id) {
        console.error('No series data available');
        return;
    }

    const syncBtn = document.getElementById('sync-btn');
    const originalHtml = syncBtn.innerHTML;

    // Show loading state
    syncBtn.disabled = true;
    syncBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Syncing...';

    fetch(`/api/sync/series/${seriesData.id}`, {
        method: 'POST'
    })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                // Update last synced display
                const syncedDisplay = document.getElementById('last-synced-display');
                if (syncedDisplay) {
                    const now = new Date().toLocaleString();
                    syncedDisplay.innerHTML = `<i class="bi bi-clock me-1"></i>Synced: ${now}`;
                }

                // Refresh collection status to update table
                setTimeout(() => refreshCollectionStatus(), 300);
            } else {
                CLU.toast('Failed to sync: ' + (data.error || 'Unknown error'), 'error');
            }
        })
        .catch(error => {
            console.error('Error syncing series:', error);
            CLU.toast('Error syncing: ' + error.message, 'error');
        })
        .finally(() => {
            syncBtn.disabled = false;
            syncBtn.innerHTML = originalHtml;
        });
}

/**
 * Refresh the collection status without reloading the page
 */
function refreshCollectionStatus() {
    if (!seriesData || !seriesData.id) {
        console.error('No series data available');
        return;
    }

    const refreshBtn = document.getElementById('refresh-btn');
    const originalHtml = refreshBtn ? refreshBtn.innerHTML : '';

    // Show loading state
    if (refreshBtn) {
        refreshBtn.disabled = true;
        refreshBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>Checking...';
    }

    const today = new Date().toISOString().split('T')[0]; // YYYY-MM-DD format

    fetch(`/api/series/${seriesData.id}/check-collection?refresh=true`)
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                // Update table rows
                const tbody = document.querySelector('#issues tbody');
                if (tbody) {
                    tbody.querySelectorAll('tr').forEach(row => {
                        const issueNumCell = row.querySelector('td.issue-number-cell');
                        const storeDateCell = row.querySelector('td.issue-date-cell');
                        const actionCell = row.querySelector('td.issue-action-cell');
                        if (!issueNumCell) return;

                        // Extract issue number from cell text (e.g., "#001" -> "1")
                        const issueNumMatch = issueNumCell.textContent.match(/#(\S+)/);
                        if (!issueNumMatch) return;

                        // Normalize issue number (remove leading zeros for lookup)
                        const rawIssueNum = issueNumMatch[1];
                        const issueNum = rawIssueNum.replace(/^0+/, '') || '0';
                        const status = data.issue_status[issueNum] || data.issue_status[rawIssueNum];

                        // Get store date from the row
                        const storeDate = storeDateCell ? storeDateCell.textContent.trim() : '';
                        const isUpcoming = storeDate && storeDate !== '-' && storeDate > today;

                        // Check for manual status
                        const manualStatus = data.manual_status ? (data.manual_status[issueNum] || data.manual_status[rawIssueNum]) : null;
                        const hasManual = manualStatus && manualStatus.status;

                        if (status || hasManual) {
                            // Update row class based on status
                            if (status && status.found) {
                                row.className = 'table-success';
                            } else if (hasManual && manualStatus.status === 'skipped') {
                                row.className = 'table-warning';
                            } else if (hasManual) {
                                row.className = 'table-success';
                            } else if (isUpcoming) {
                                row.className = 'table-info';
                            } else {
                                row.className = 'table-danger';
                            }

                            // Update cell content with icon and wanted badge
                            const paddedNum = /^\d+$/.test(rawIssueNum) ? rawIssueNum : rawIssueNum;
                            let iconClass, iconTitle, iconColor;

                            if (status && status.found) {
                                iconClass = 'check-circle-fill';
                                iconTitle = 'Found in collection';
                                iconColor = 'text-success';
                            } else if (hasManual) {
                                iconClass = manualStatus.status === 'owned' ? 'bookmark-check-fill' : 'skip-forward-circle-fill';
                                iconTitle = manualStatus.status === 'owned' ? 'Owned' : 'Skipped';
                                if (manualStatus.notes) iconTitle += ': ' + manualStatus.notes;
                                iconColor = 'text-success';
                            } else {
                                iconClass = 'x-circle-fill';
                                iconTitle = 'Not found';
                                iconColor = 'text-danger';
                            }

                            let cellHtml = `<i class="bi bi-${iconClass} ${iconColor} me-1" title="${iconTitle}"></i>#${paddedNum}`;

                            // Add "Wanted" badge if not found and not manually marked and not upcoming
                            if ((!status || !status.found) && !hasManual && !isUpcoming) {
                                cellHtml += '<span class="badge bg-warning text-dark ms-2">Wanted</span>';
                            }

                            issueNumCell.innerHTML = cellHtml;

                            // Update action buttons
                            if (actionCell) {
                                if (status && status.found && status.file_path) {
                                    // The path and number ride in data-* on the group
                                    // (escaped once, decoded by the parser); the
                                    // handlers are fixed strings that read them back.
                                    const issuePath = CLU.escapeHtml(status.file_path.replace(/\\/g, '/'));
                                    actionCell.innerHTML = `
                                        <div class="btn-group" role="group" data-issue-path="${issuePath}" data-issue-num="${CLU.escapeHtml(issueNum)}">
                                            <button aria-label="View CBZ Info" type="button" class="btn btn-sm btn-outline-info text-info"
                                                onclick="const g = this.closest('[data-issue-path]').dataset; viewIssueFile(g.issuePath, g.issueNum)"
                                                title="View CBZ Info">
                                                <i class="bi bi-eye"></i>
                                            </button>
                                            <button aria-label="Edit CBZ" type="button" class="btn btn-sm btn-outline-primary"
                                                onclick="editIssueFile(this.closest('[data-issue-path]').dataset.issuePath)"
                                                title="Edit CBZ">
                                                <i class="bi bi-pencil"></i>
                                            </button>
                                            <div class="dropdown d-inline-block">
                                                <button aria-label="More options" class="btn btn-sm btn-outline-secondary" type="button"
                                                    data-bs-toggle="dropdown" aria-expanded="false" title="More options"
                                                    data-bs-popper-config='{"strategy":"fixed"}'>
                                                    <i class="bi bi-three-dots-vertical"></i>
                                                </button>
                                                <ul class="dropdown-menu dropdown-menu-end shadow">
                                                    <li><a class="dropdown-item" href="#"
                                                            onclick="fetchIssueMetadata(this.closest('[data-issue-path]').dataset.issuePath); return false;">
                                                            <i class="bi bi-cloud-download me-2"></i>Fetch Metadata
                                                        </a></li>
                                                    <li><hr class="dropdown-divider"></li>
                                                    <li><a class="dropdown-item" href="#"
                                                            onclick="executeIssueScript('crop', this.closest('[data-issue-path]').dataset.issuePath); return false;">
                                                            <i class="bi bi-crop me-2"></i>Crop Cover
                                                        </a></li>
                                                    <li><a class="dropdown-item" href="#"
                                                            onclick="executeIssueScript('remove', this.closest('[data-issue-path]').dataset.issuePath); return false;">
                                                            <i class="bi bi-file-minus me-2"></i>Remove 1st Image
                                                        </a></li>
                                                    <li><a class="dropdown-item" href="#"
                                                            onclick="executeIssueScript('single_file', this.closest('[data-issue-path]').dataset.issuePath); return false;">
                                                            <i class="bi bi-hammer me-2"></i>Rebuild
                                                        </a></li>
                                                    <li><a class="dropdown-item" href="#"
                                                            onclick="executeIssueScript('enhance_single', this.closest('[data-issue-path]').dataset.issuePath); return false;">
                                                            <i class="bi bi-stars me-2"></i>Enhance
                                                        </a></li>
                                                    <li><a class="dropdown-item" href="#"
                                                            onclick="executeIssueScript('add', this.closest('[data-issue-path]').dataset.issuePath); return false;">
                                                            <i class="bi bi-file-plus me-2"></i>Add Blank to End
                                                        </a></li>
                                                    <li><hr class="dropdown-divider"></li>
                                                    <li><a class="dropdown-item text-danger" href="#"
                                                            onclick="const g = this.closest('[data-issue-path]').dataset; deleteIssueFile(g.issuePath, g.issueNum); return false;">
                                                            <i class="bi bi-trash me-2"></i>Delete Issue
                                                        </a></li>
                                                </ul>
                                            </div>
                                        </div>
                                    `;
                                } else if (hasManual) {
                                    // Manually marked - show clear button
                                    actionCell.innerHTML = `
                                        <button aria-label="Clear ${CLU.escapeHtml(manualStatus.status)} status" class="btn btn-sm btn-info"
                                            data-issue-num="${CLU.escapeHtml(issueNum)}"
                                            onclick="clearManualStatus(this.dataset.issueNum)"
                                            title="Clear ${CLU.escapeHtml(manualStatus.status)} status">
                                            <i class="bi bi-arrow-counterclockwise"></i>
                                        </button>
                                    `;
                                } else {
                                    // Not found - show search with mark dropdown
                                    const seriesName = seriesData.name || '';
                                    // Year comes off the row (server-rendered from the
                                    // issue's store/cover date) so the search stays as
                                    // narrow as it is before a refresh.
                                    const issueYear = row.dataset.issueYear || '';
                                    actionCell.innerHTML = `
                                        <div class="btn-group" role="group" data-issue-num="${CLU.escapeHtml(issueNum)}">
                                            <button aria-label="Search GetComics" class="btn btn-sm btn-outline-primary"
                                                data-series="${CLU.escapeHtml(seriesName)}" data-issue="${CLU.escapeHtml(issueNum)}" data-year="${CLU.escapeHtml(issueYear)}"
                                                onclick="searchGetComics(this.dataset.series, this.dataset.issue, this.dataset.year)"
                                                title="Search GetComics">
                                                <i class="bi bi-search"></i>
                                            </button>
                                            <button class="btn btn-sm btn-outline-secondary dropdown-toggle dropdown-toggle-split"
                                                data-bs-toggle="dropdown" aria-expanded="false" title="Mark issue"
                                                data-bs-popper-config='{"strategy":"fixed"}'>
                                                <span class="visually-hidden">Toggle Dropdown</span>
                                            </button>
                                            <ul class="dropdown-menu dropdown-menu-end shadow">
                                                <li><a class="dropdown-item" href="#"
                                                        onclick="markIssue(this.closest('[data-issue-num]').dataset.issueNum, 'owned'); return false;">
                                                        <i class="bi bi-bookmark-check me-2"></i>Mark as Owned
                                                    </a></li>
                                                <li><a class="dropdown-item" href="#"
                                                        onclick="markIssue(this.closest('[data-issue-num]').dataset.issueNum, 'skipped'); return false;">
                                                        <i class="bi bi-skip-forward-circle me-2"></i>Mark as Skipped
                                                    </a></li>
                                            </ul>
                                        </div>
                                    `;
                                }
                            }
                        }
                    });
                }

                // Post-refresh: deselect issues that are now found/owned (table-success)
                if (typeof selectedIssues !== 'undefined' && selectedIssues.size > 0) {
                    const toRemove = [];
                    selectedIssues.forEach(num => {
                        const r = document.querySelector(`tr[data-issue-number="${num}"]`);
                        // Keep selected if wanted (table-danger) or skipped (table-warning)
                        if (r && !r.classList.contains('table-danger') && !r.classList.contains('table-warning')) {
                            toRemove.push(num);
                            r.classList.remove('bulk-selected');
                            const cb = r.querySelector('.issue-checkbox');
                            if (cb) cb.checked = false;
                        }
                    });
                    toRemove.forEach(n => selectedIssues.delete(n));
                    updateBulkActionBar();
                    updateSelectAllCheckbox();
                }

                // Update footer counts
                const footer = document.querySelector('#issues .card-footer small:first-child');
                if (footer) {
                    const manualCount = data.manual_count || 0;
                    const wantedCount = data.missing_count || (data.total_count - data.found_count - manualCount);
                    let footerHtml = `
                        <span class="text-success"><i class="bi bi-check-circle-fill me-1"></i>${data.found_count} found</span>
                    `;
                    if (manualCount > 0) {
                        footerHtml += `
                            <span class="mx-2">|</span>
                            <span class="text-success"><i class="bi bi-bookmark-check me-1"></i>${manualCount} marked</span>
                        `;
                    }
                    footerHtml += `
                        <span class="mx-2">|</span>
                        <span class="text-warning"><i class="bi bi-star-fill me-1"></i>${wantedCount} wanted</span>
                    `;
                    footer.innerHTML = footerHtml;
                }

            } else {
                CLU.toast('Failed to refresh: ' + (data.error || 'Unknown error'), 'error');
            }
        })
        .catch(error => {
            console.error('Error refreshing collection status:', error);
            CLU.toast('Error refreshing: ' + error.message, 'error');
        })
        .finally(() => {
            if (refreshBtn) {
                refreshBtn.disabled = false;
                refreshBtn.innerHTML = originalHtml;
            }
        });
}

/**
 * View CBZ info for an issue file
 * @param {string} filePath - Full path to the file
 * @param {string} issueNumber - Issue number (for reference)
 */
function viewIssueFile(filePath, issueNumber) {
    const fileName = filePath.split('/').pop();
    const directoryPath = filePath.substring(0, filePath.lastIndexOf('/'));
    // Call files.js function - pass empty array for fileList since we're viewing single file
    showCBZInfo(filePath, fileName, directoryPath, []);
}

/**
 * Edit an issue file
 * @param {string} filePath - Full path to the file
 */
function editIssueFile(filePath) {
    openEditModal(filePath);
}

// How long a failed rename's error toast stays up before the page reloads.
const ISSUE_RENAME_FAILED_RELOAD_MS = 6000;

/**
 * The reload that follows Fetch Metadata, held back while the page is busy.
 *
 * A reload aborts every request the page still has open and closes any modal.
 * Fetching a second issue while the first is searching used to lose the
 * second one's client-driven rename (the server still wrote its ComicInfo),
 * or shut its series selection modal mid-pick. So the reload waits until no
 * write request is in flight and no modal is open, and re-checks when its
 * timer fires: a response handler may have started the next request (the
 * rename) or opened a selection modal in the meantime.
 *
 * "In flight" is every non-GET fetch, counted by a wrapper installed on the
 * first Fetch Metadata. The cascade's requests are spread over
 * clu-metadata.js and the files.js selection modals, and a cancelled modal
 * reports to nobody, so the requests themselves are the one reliable signal.
 */
const issueMetadataReload = {
    wanted: false,
    delay: 0,
    inFlight: 0,
    timer: null,
    installed: false,

    install: function () {
        if (this.installed) return;
        this.installed = true;
        const self = this;
        const inner = window.fetch;
        window.fetch = function (input, init) {
            const method = String((init && init.method) || (input && input.method) || 'GET').toUpperCase();
            const promise = inner.apply(this, arguments);
            if (method === 'GET') return promise;
            self.inFlight += 1;
            const done = function () {
                self.inFlight -= 1;
                self.check();
            };
            promise.then(done, done);
            return promise;
        };
        document.addEventListener('hidden.bs.modal', function () { self.check(); });
    },

    busy: function () {
        return this.inFlight > 0 || !!document.querySelector('.modal.show');
    },

    /** Ask for a reload `delay` ms after the page next goes idle. */
    request: function (delay) {
        this.wanted = true;
        this.delay = Math.max(this.delay, delay);
        this.check();
    },

    check: function () {
        if (!this.wanted || this.timer || this.busy()) return;
        const self = this;
        this.timer = setTimeout(function () {
            self.timer = null;
            if (self.busy()) return;   // its settle / hidden.bs.modal re-checks
            window.location.reload();
        }, this.delay);
    }
};

/**
 * Fetch metadata for an issue file from the configured providers (the same
 * cascade as the File Manager's cloud button), then reload so the row picks
 * up the refreshed ComicInfo and any rename.
 * @param {string} filePath - Full path to the file
 */
function fetchIssueMetadata(filePath) {
    const fileName = filePath.split('/').pop();
    // ComicInfo is read and written only inside zip archives.
    if (!/\.(cbz|zip)$/i.test(fileName)) {
        CLU.toast('Fetch Metadata works only on CBZ files. Convert this file first.', 'warning');
        return;
    }
    issueMetadataReload.install();
    window._cluMetadata = {
        getLibraryId: function () { return null; },
        onMetadataFound: function (fp, data) {
            // window._cluMetadata is one global, read when a response lands:
            // a fetch started on another issue meanwhile has replaced it. Take
            // the name from the path this response is for, never a closure.
            const name = fp.split('/').pop();
            // The rename is client-driven; wait for it (success or failure)
            // so the reload sees the new path and the ComicInfo just written.
            // A failed rename reloads late, so its error toast can be read.
            const settled = function (ok) {
                issueMetadataReload.request(ok ? 1500 : ISSUE_RENAME_FAILED_RELOAD_MS);
            };
            const renaming = CLU.maybeRenameAfterMetadata(fp, name, data, null, settled);
            if (!renaming) issueMetadataReload.request(1500);
        },
        onBatchComplete: function () {}
    };
    CLU.searchMetadata(filePath, fileName);
}

/**
 * Execute a script on an issue file
 * @param {string} scriptType - crop, remove, single_file, enhance_single, add
 * @param {string} filePath - Full path to the file
 */
function executeIssueScript(scriptType, filePath) {
    // Drive the shared streaming op directly so completion reloads the series
    // page (refreshing the issue's found-state and actions). The files.js
    // wrapper instead refreshes the file-browser panels, which don't exist here.
    window._cluStreaming = {
        onComplete: function () {
            setTimeout(function () { window.location.reload(); }, 1500);
        },
        onError: function () {}
    };
    CLU.executeStreamingOp(scriptType, filePath);
}

/**
 * Delete an issue's file from the collection and mark the issue as wanted again.
 * The file is moved to the trash and any manual owned/skipped mark is cleared.
 * @param {string} filePath - Full path to the file
 * @param {string} issueNumber - Issue number the file satisfies
 */
function deleteIssueFile(filePath, issueNumber) {
    if (!seriesData || !seriesData.id) {
        console.error('No series data available');
        return;
    }
    if (!window.CLU || typeof CLU.showDeleteConfirmation !== 'function') {
        console.error('clu-delete.js not loaded');
        return;
    }

    const fileName = filePath.split('/').pop();

    // Contract for clu-delete.js — set per call because the endpoint carries
    // the issue number.
    window._cluDelete = {
        deleteEndpoint: `/api/series/${seriesData.id}/issue/${encodeURIComponent(issueNumber)}/delete-file`,
        deletePayload: function (path) {
            return { path: path };
        },
        onDeleteComplete: function () {
            CLU.showSuccess(`Deleted — issue #${issueNumber} is wanted again`);
            // Re-scan the folder so the row flips to Wanted.
            refreshCollectionStatus();
        },
        onDeleteError: function (path, error) {
            CLU.showError('Failed to delete issue: ' + (error || 'Unknown error'));
        }
    };

    CLU.showDeleteConfirmation(filePath, fileName, {
        note: `Issue #${issueNumber} goes back on the wanted list.`
    });
}

/**
 * Hide the progress indicator
 */
function hideProgressIndicator() {
    const progressContainer = document.getElementById('progress-container');
    if (progressContainer) {
        progressContainer.style.display = 'none';
    }
}

/**
 * Open the mark issue modal
 * @param {string} issueNumber - Issue number to mark
 * @param {string} status - 'owned' or 'skipped'
 */
function markIssue(issueNumber, status) {
    document.getElementById('markIssueNumber').value = issueNumber;
    document.getElementById('markNotes').value = '';

    // Set the status radio button
    if (status === 'skipped') {
        document.getElementById('markSkipped').checked = true;
    } else {
        document.getElementById('markOwned').checked = true;
    }

    const modal = new bootstrap.Modal(document.getElementById('markIssueModal'));
    modal.show();
}

/**
 * Submit the mark issue form
 */
function submitMarkIssue() {
    if (!seriesData || !seriesData.id) {
        console.error('No series data available');
        return;
    }

    const issueNumber = document.getElementById('markIssueNumber').value;
    const status = document.querySelector('input[name="markStatus"]:checked').value;
    const notes = document.getElementById('markNotes').value.trim();

    fetch(`/api/series/${seriesData.id}/issue/${issueNumber}/manual-status`, {
        method: 'POST',
        headers: {
            'Content-Type': 'application/json'
        },
        body: JSON.stringify({
            status: status,
            notes: notes || null
        })
    })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                // Close modal
                bootstrap.Modal.getInstance(document.getElementById('markIssueModal')).hide();

                // Update the row in the table
                updateIssueRow(issueNumber, status, notes);

                // Show success toast or notification
                console.log(`Issue #${issueNumber} marked as ${status}`);
            } else {
                CLU.toast('Failed to mark issue: ' + (data.error || 'Unknown error'), 'error');
            }
        })
        .catch(error => {
            console.error('Error marking issue:', error);
            CLU.toast('Error marking issue', 'error');
        });
}

/**
 * Clear manual status for an issue
 * @param {string} issueNumber - Issue number to clear
 */
function clearManualStatus(issueNumber) {
    if (!seriesData || !seriesData.id) {
        console.error('No series data available');
        return;
    }

    fetch(`/api/series/${seriesData.id}/issue/${issueNumber}/manual-status`, {
        method: 'DELETE'
    })
        .then(response => response.json())
        .then(data => {
            if (data.success) {
                // Refresh to show updated status
                refreshCollectionStatus();
            } else {
                CLU.toast('Failed to clear status: ' + (data.error || 'Unknown error'), 'error');
            }
        })
        .catch(error => {
            console.error('Error clearing status:', error);
            CLU.toast('Error clearing status', 'error');
        });
}

/**
 * Update a single issue row after marking
 * @param {string} issueNumber - Issue number
 * @param {string} status - 'owned' or 'skipped'
 * @param {string} notes - Optional notes
 */
function updateIssueRow(issueNumber, status, notes) {
    // Find the row by data attribute
    const row = document.querySelector(`tr[data-issue-number="${issueNumber}"]`);
    if (!row) {
        // Fallback: refresh the whole collection status
        refreshCollectionStatus();
        return;
    }

    // Update row class based on status
    row.className = status === 'skipped' ? 'table-warning' : 'table-success';

    // Update the icon in the first cell
    const firstCell = row.querySelector('td.issue-number-cell');
    if (firstCell) {
        const icon = firstCell.querySelector('i');
        if (icon) {
            const iconClass = status === 'owned' ? 'bookmark-check-fill' : 'skip-forward-circle-fill';
            const title = status === 'owned' ? 'Owned' : 'Skipped';
            icon.className = `bi bi-${iconClass} text-success me-1`;
            icon.title = notes ? `${title}: ${notes}` : title;
        }

        // Remove "Wanted" badge if present
        const wantedBadge = firstCell.querySelector('.badge');
        if (wantedBadge) {
            wantedBadge.remove();
        }
    }

    // Update action cell to show clear button
    const actionCell = row.querySelector('td.issue-action-cell');
    if (actionCell) {
        actionCell.innerHTML = `
            <button aria-label="Clear ${CLU.escapeHtml(status)} status" class="btn btn-sm btn-outline-secondary"
                data-issue-num="${CLU.escapeHtml(issueNumber)}"
                onclick="clearManualStatus(this.dataset.issueNum)"
                title="Clear ${CLU.escapeHtml(status)} status">
                <i class="bi bi-arrow-counterclockwise"></i>
            </button>
        `;
    }

    // Update footer counts
    updateFooterCounts();
}

/**
 * Update the footer counts after marking/clearing an issue
 */
function updateFooterCounts() {
    // Count rows by class
    const successRows = document.querySelectorAll('#issues tbody tr.table-success').length;
    const dangerRows = document.querySelectorAll('#issues tbody tr.table-danger').length;
    const totalRows = document.querySelectorAll('#issues tbody tr').length;

    // Update footer - this is a simplified version, full refresh might be better
    const footer = document.querySelector('.card-footer small');
    if (footer) {
        // Refresh the whole collection status for accurate counts
        refreshCollectionStatus();
    }
}

// =============================================================================
// Bulk Selection
// =============================================================================

/** Set of currently selected issue numbers (strings) */
const selectedIssues = new Set();

/** Last clicked checkbox element for Shift+Click range selection */
let lastClickedIssueCheckbox = null;

/**
 * Toggle a single issue's selection state
 */
function toggleIssueSelection(checkbox) {
    const issueNum = checkbox.dataset.issueNumber;
    const row = checkbox.closest('tr');

    if (checkbox.checked) {
        selectedIssues.add(issueNum);
        row.classList.add('bulk-selected');
    } else {
        selectedIssues.delete(issueNum);
        row.classList.remove('bulk-selected');
    }

    updateBulkActionBar();
    updateSelectAllCheckbox();
}

/**
 * Handle Shift+Click for range selection on checkboxes
 */
function handleIssueCheckboxClick(event, checkbox) {
    if (event.shiftKey && lastClickedIssueCheckbox && lastClickedIssueCheckbox !== checkbox) {
        const allCheckboxes = Array.from(document.querySelectorAll('.issue-checkbox'));
        const startIdx = allCheckboxes.indexOf(lastClickedIssueCheckbox);
        const endIdx = allCheckboxes.indexOf(checkbox);

        if (startIdx !== -1 && endIdx !== -1) {
            const [minIdx, maxIdx] = startIdx < endIdx ? [startIdx, endIdx] : [endIdx, startIdx];
            const newState = checkbox.checked;

            for (let i = minIdx; i <= maxIdx; i++) {
                const cb = allCheckboxes[i];
                const row = cb.closest('tr');
                cb.checked = newState;

                if (newState) {
                    selectedIssues.add(cb.dataset.issueNumber);
                    row.classList.add('bulk-selected');
                } else {
                    selectedIssues.delete(cb.dataset.issueNumber);
                    row.classList.remove('bulk-selected');
                }
            }

            updateBulkActionBar();
            updateSelectAllCheckbox();
        }
    }

    lastClickedIssueCheckbox = checkbox;
}

/**
 * Toggle select-all checkbox: check selects only "wanted" (table-danger) rows; uncheck deselects all
 */
function toggleSelectAllIssues(selectAllCheckbox) {
    if (selectAllCheckbox.checked) {
        // Select all wanted (table-danger) rows
        document.querySelectorAll('#issues tbody tr.table-danger').forEach(row => {
            const cb = row.querySelector('.issue-checkbox');
            if (cb) {
                cb.checked = true;
                selectedIssues.add(cb.dataset.issueNumber);
                row.classList.add('bulk-selected');
            }
        });
    } else {
        // Deselect all
        document.querySelectorAll('.issue-checkbox').forEach(cb => {
            cb.checked = false;
            const row = cb.closest('tr');
            row.classList.remove('bulk-selected');
        });
        selectedIssues.clear();
    }

    updateBulkActionBar();
}

/**
 * Sync the select-all header checkbox with current selection state
 */
function updateSelectAllCheckbox() {
    const selectAll = document.getElementById('selectAllIssues');
    if (!selectAll) return;

    const wantedCheckboxes = [];
    document.querySelectorAll('#issues tbody tr.table-danger .issue-checkbox').forEach(cb => {
        wantedCheckboxes.push(cb);
    });

    if (wantedCheckboxes.length === 0) {
        selectAll.checked = false;
        selectAll.indeterminate = false;
        return;
    }

    const checkedCount = wantedCheckboxes.filter(cb => cb.checked).length;

    if (checkedCount === 0) {
        selectAll.checked = false;
        selectAll.indeterminate = false;
    } else if (checkedCount === wantedCheckboxes.length) {
        selectAll.checked = true;
        selectAll.indeterminate = false;
    } else {
        selectAll.checked = false;
        selectAll.indeterminate = true;
    }
}

/**
 * Show/hide the bulk action bar and update count
 */
function updateBulkActionBar() {
    const bar = document.getElementById('bulkActionBar');
    if (!bar) return;

    if (selectedIssues.size > 0) {
        bar.style.display = 'block';
        document.getElementById('bulkSelectionCount').textContent =
            `${selectedIssues.size} issue${selectedIssues.size !== 1 ? 's' : ''} selected`;

        // Show "Mark as Wanted" button if any selected issues have manual status (skipped/owned)
        const wantedBtn = document.getElementById('bulkMarkWantedBtn');
        if (wantedBtn) {
            let hasManualSelected = false;
            selectedIssues.forEach(num => {
                const row = document.querySelector(`tr[data-issue-number="${num}"]`);
                if (row && (row.classList.contains('table-warning') || row.classList.contains('table-success'))) {
                    hasManualSelected = true;
                }
            });
            wantedBtn.style.display = hasManualSelected ? 'inline-block' : 'none';
        }
    } else {
        bar.style.display = 'none';
    }
}

/**
 * Clear all issue selections
 */
function clearIssueSelection() {
    selectedIssues.clear();
    lastClickedIssueCheckbox = null;

    document.querySelectorAll('.issue-checkbox').forEach(cb => {
        cb.checked = false;
        cb.closest('tr').classList.remove('bulk-selected');
    });

    const selectAll = document.getElementById('selectAllIssues');
    if (selectAll) {
        selectAll.checked = false;
        selectAll.indeterminate = false;
    }

    updateBulkActionBar();
}

/**
 * Bulk mark selected issues via API
 * @param {string} status - 'owned' or 'skipped'
 */
async function bulkMarkIssues(status) {
    if (!seriesData || !seriesData.id) {
        console.error('No series data available');
        return;
    }

    if (selectedIssues.size === 0) return;

    const issueNumbers = Array.from(selectedIssues);
    const bar = document.getElementById('bulkActionBar');
    const buttons = bar.querySelectorAll('button');
    buttons.forEach(btn => btn.disabled = true);

    try {
        const resp = await fetch(`/api/series/${seriesData.id}/bulk-manual-status`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                issue_numbers: issueNumbers,
                status: status
            })
        });
        const data = await resp.json();

        if (data.success) {
            // Update each row in the table
            issueNumbers.forEach(num => {
                updateIssueRow(num, status, null);
            });

            // Clear selection
            clearIssueSelection();

            // Show success toast
            CLU.toast(`${data.count} issue${data.count !== 1 ? 's' : ''} marked as ${status}`, 'success');
        } else {
            CLU.toast('Failed to bulk mark issues: ' + (data.error || 'Unknown error'), 'error');
        }
    } catch (e) {
        console.error('Error bulk marking issues:', e);
        CLU.toast('Error: ' + e.message, 'error');
    } finally {
        buttons.forEach(btn => btn.disabled = false);
    }
}

/**
 * Bulk clear manual status (mark as wanted) for selected issues
 */
async function bulkClearManualStatus() {
    if (!seriesData || !seriesData.id) {
        console.error('No series data available');
        return;
    }

    if (selectedIssues.size === 0) return;

    // Filter to only issues that have manual status (table-warning or table-success with manual mark)
    const issueNumbers = Array.from(selectedIssues).filter(num => {
        const row = document.querySelector(`tr[data-issue-number="${num}"]`);
        return row && (row.classList.contains('table-warning') || row.classList.contains('table-success'));
    });

    if (issueNumbers.length === 0) return;

    const bar = document.getElementById('bulkActionBar');
    const buttons = bar.querySelectorAll('button');
    buttons.forEach(btn => btn.disabled = true);

    try {
        const resp = await fetch(`/api/series/${seriesData.id}/bulk-manual-status`, {
            method: 'DELETE',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                issue_numbers: issueNumbers
            })
        });
        const data = await resp.json();

        if (data.success) {
            // Clear selection
            clearIssueSelection();

            // Refresh to get updated row states
            refreshCollectionStatus();

            // Show success toast
            CLU.toast(`${data.count} issue${data.count !== 1 ? 's' : ''} cleared to wanted`, 'success');
        } else {
            CLU.toast('Failed to clear manual status: ' + (data.error || 'Unknown error'), 'error');
        }
    } catch (e) {
        console.error('Error clearing manual status:', e);
        CLU.toast('Error: ' + e.message, 'error');
    } finally {
        buttons.forEach(btn => btn.disabled = false);
    }
}
