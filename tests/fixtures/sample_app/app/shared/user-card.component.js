angular.module('sampleApp').component('userCard', {
  bindings: { user: '<' },
  templateUrl: 'app/shared/user-card.html',
  controller: function () {
    this.initials = function () { return (this.user.name || '?').charAt(0); };
  }
});
