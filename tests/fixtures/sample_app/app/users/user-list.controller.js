angular.module('sampleApp')
  .controller('UserListController', ['$scope', 'UserService', 'SessionService', function ($scope, UserService, SessionService) {
    var vm = this;
    vm.users = [];
    UserService.list().then(function (users) { vm.users = users; });
    vm.select = function (u) { SessionService.login(u.id); };
    $scope.$on('session:changed', function (evt, user) { vm.active = user; });
    $scope.$on('$destroy', function () { vm.users = []; });
  }]);
