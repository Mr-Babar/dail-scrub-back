class BranchScopedViewSetMixin:
    """
    Use on every ViewSet whose model inherits `BranchScopedModel`.

    * Reads: queryset is limited to the user's branch (all branches for
      Company Admin / super user, who may narrow with `?branch=<uuid>`).
    * Writes: the branch is forced to the user's own branch on the server, so
      a client can never write into another branch.
    """

    def get_queryset(self):
        queryset = super().get_queryset().for_user(self.request.user)
        branch_id = self.request.query_params.get("branch")
        if branch_id and self.request.user.can_access_all_branches:
            queryset = queryset.filter(branch_id=branch_id)
        return queryset

    def perform_create(self, serializer):
        user = self.request.user
        if user.can_access_all_branches:
            serializer.save()  # the serializer requires an explicit branch
        else:
            serializer.save(branch_id=user.branch_id)
