/* ==========================================================================
   Config page → Music Users card builder.

   Extracted verbatim from config.js. The collector still reads the rendered
   `.user-card` inputs from the DOM; this module only adds/removes cards and
   keeps their title in sync.
   ========================================================================== */

(function () {
  'use strict';

  function addNewUser() {
    const container = document.getElementById('usersContainer');
    if (!container) return;
    const emptyMessage = document.getElementById('emptyUsersMessage');
    if (emptyMessage) emptyMessage.remove();
    const existingCards = container.querySelectorAll('.user-card');
    const userIndex = existingCards.length;

    const userCard = document.createElement('div');
    userCard.className = 'user-card mb-4 p-3 border rounded';
    userCard.setAttribute('data-user-index', userIndex);
    userCard.innerHTML = `
      <div class="d-flex justify-content-between align-items-center mb-3">
        <h6 class="mb-0">User ${userIndex + 1}: <span class="user-display-value">New User</span></h6>
        <button type="button" class="btn btn-sm btn-outline-danger" onclick="removeUser(${userIndex})">
          <i class="bi bi-trash"></i> Remove
        </button>
      </div>
      <div class="mb-3">
        <h6 class="text-primary mb-2"><i class="bi bi-music-note-beamed"></i> Navidrome</h6>
        <div class="row g-2">
          <div class="col-12">
            <label class="form-label form-label-sm">Display Name</label>
            <input type="text" class="form-control form-control-sm user-display-name" placeholder="My Name" onchange="updateUserTitle(this)">
          </div>
          <div class="col-12">
            <label class="form-label form-label-sm">Navidrome Base URL</label>
            <input type="text" class="form-control form-control-sm user-nav-url" placeholder="http://localhost:4533">
          </div>
          <div class="col-12 col-sm-6">
            <label class="form-label form-label-sm">Username</label>
            <input type="text" class="form-control form-control-sm user-nav-username" placeholder="username">
          </div>
          <div class="col-12 col-sm-6">
            <label class="form-label form-label-sm">Password</label>
            <input type="password" class="form-control form-control-sm user-nav-password" placeholder="••••••••">
          </div>
        </div>
      </div>
      <div class="mb-3">
        <h6 class="text-info mb-2"><i class="bi bi-database-fill"></i> Last.fm</h6>
        <div class="row g-2">
          <div class="col-12">
            <label class="form-label form-label-sm">Last.fm Username</label>
            <input type="text" class="form-control form-control-sm user-lastfm-username" placeholder="lastfm_username">
            <small class="form-text text-muted">Your Last.fm username (for personalized recommendations)</small>
          </div>
        </div>
      </div>
      <div class="mb-3">
        <h6 class="text-secondary mb-2"><i class="bi bi-headphones"></i> ListenBrainz</h6>
        <div class="row g-2">
          <div class="col-12">
            <label class="form-label form-label-sm">ListenBrainz User Token</label>
            <input type="text" class="form-control form-control-sm user-listenbrainz-token" placeholder="listenbrainz_user_token">
            <small class="form-text text-muted">Your ListenBrainz personal token from <a href="https://listenbrainz.org/settings/" target="_blank">listenbrainz.org/settings/</a></small>
          </div>
        </div>
      </div>
    `;
    container.appendChild(userCard);
  }

  function removeUser(idx) {
    const userCards = document.querySelectorAll('.user-card');
    if (userCards[idx]) userCards[idx].remove();
  }

  function updateUserTitle(displayNameInput) {
    const userCard = displayNameInput.closest('.user-card');
    if (!userCard) return;
    const displayValue = userCard.querySelector('.user-display-value');
    if (displayValue) displayValue.textContent = displayNameInput.value.trim() || 'New User';
  }

  window.addNewUser = addNewUser;
  window.removeUser = removeUser;
  window.updateUserTitle = updateUserTitle;
})();
