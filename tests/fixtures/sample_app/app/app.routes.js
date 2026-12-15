angular.module('sampleApp').config(['$routeProvider', function ($routeProvider) {
  $routeProvider
    .when('/users', {
      templateUrl: 'app/users/user-list.html',
      controller: 'UserListController',
      controllerAs: 'vm'
    })
    .otherwise({ redirectTo: '/users' });
}]);
