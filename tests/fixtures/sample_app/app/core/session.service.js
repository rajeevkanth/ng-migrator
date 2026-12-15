angular.module('sampleApp').factory('SessionService', ['$rootScope', '$q', 'UserService',
  function ($rootScope, $q, UserService) {
    var current = null;
    return {
      login: function (id) {
        return UserService.get(id).then(function (user) {
          current = user;
          $rootScope.$broadcast('session:changed', user);
          return user;
        });
      },
      current: function () { return current; }
    };
  }]);
