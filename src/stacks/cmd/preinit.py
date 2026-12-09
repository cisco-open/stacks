from .. import helpers
from . import base
from . import preflight


def preinit(ctx):
    with preflight.check(ctx) as (variables_plain, variables_environments, source):
        helpers.directory_remove(ctx.work_dir, keep=[".terraform", ".terraformrc", ".terraform.lock.hcl"])

        variables_predefined = {
            "stacks_path": f"stacks/{ctx.stack}/layer/{ctx.layer}",
            "stacks_root": "/".join([".."] * (len(ctx.work_dir.parts) - len(ctx.root_dir.parts))),
            "stacks_stack": ctx.stack,
            "stacks_layer": ctx.layer,
            "stacks_environment": ctx.env,
            "stacks_subenvironment": ctx.subenv or "",
            "stacks_instance": ctx.instance or "",
            "stacks_environments": variables_environments,
        }

        helpers.copy_files(ctx.stacks_dir, ctx.work_dir, include=["*.tf", "*.tfvars.jinja"], prefix="common_")
        helpers.copy_files(ctx.stack_dir, ctx.work_dir, include=["*.tfvars.jinja"], prefix="stack_")
        base.copy_base(ctx, source)
        helpers.copy_files(ctx.path, ctx.work_dir, include=["*.tfvars.jinja"], prefix="layer_")

    helpers.jinja2_render(
        ctx=ctx,
        patterns=[ctx.work_dir.joinpath("*.tfvars.jinja")],
        data={
            "var": {
                **variables_plain,
                **variables_predefined,
            }
        },
    )

    variables = {
        **preflight.read_variables(ctx, rendered=True),
        **variables_predefined,
    }

    helpers.jinja2_render(
        ctx=ctx,
        patterns=[ctx.work_dir.joinpath("*.tf")],
        data={"var": variables},
    )

    variables_declared = [list(variable.keys())[0] for variable in helpers.hcl2_read([ctx.work_dir.joinpath("*.tf")]).get("variable", [])]

    helpers.json_write(
        {
            "variable": {
                variable: {}
                for variable in {
                    **variables,
                    **helpers.hcl2_read([ctx.work_dir.joinpath("*.auto.tfvars")]),
                }
                if variable not in variables_declared
            }
        },
        ctx.universe_file,
    )

    helpers.json_write(variables, ctx.variables_file)
