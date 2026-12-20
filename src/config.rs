use clap::Parser;
#[derive(Parser, Debug, Clone)]
#[command(version, about = "Windows desktop MCP server")]
pub struct Config {
    #[arg(long,env="YCU_TRANSPORT",default_value="stdio",value_parser=["stdio","http"])]
    pub transport: String,
    #[arg(long, env = "YCU_HOST", default_value = "127.0.0.1")]
    pub host: String,
    #[arg(long, env = "YCU_PORT", default_value_t = 8790)]
    pub port: u16,
    #[arg(long, env = "YCU_TOKEN", default_value = "")]
    pub token: String,
    #[arg(long, env = "YCU_DESKTOP", default_value = "auto")]
    pub desktop: String,
    #[arg(long, env = "YCU_VIEWER_PORT", default_value_t = 8770)]
    pub viewer_port: u16,
    #[arg(long, env = "YCU_MAX_WIDTH", default_value_t = 1280)]
    pub max_width: u32,
    #[arg(long, env = "YCU_MAX_HEIGHT", default_value_t = 800)]
    pub max_height: u32,
    #[arg(long,env="YCU_IMAGE_FORMAT",default_value="png",value_parser=["png","jpeg"])]
    pub image_format: String,
    #[arg(long, env = "YCU_TAKEOVER_SECONDS", default_value_t = 2.)]
    pub takeover_seconds: f64,
    #[arg(long, env = "YCU_PAUSE_HOTKEY", default_value = "ctrl+alt+esc")]
    pub pause_hotkey: String,
    #[arg(long,env="YCU_OVERLAY",default_value="active",value_parser=["active","off","always"])]
    pub overlay: String,
    #[arg(long, env = "YCU_OVERLAY_SECONDS", default_value_t = 60.)]
    pub overlay_seconds: f64,
    #[arg(long, env = "YCU_LOG_LEVEL", default_value = "INFO")]
    pub log_level: String,
    #[arg(long,env="YCU_VIEWER",default_value_t=true,action=clap::ArgAction::Set,num_args=0..=1,default_missing_value="true",value_parser=clap::builder::BoolishValueParser::new())]
    pub viewer: bool,
    #[arg(long)]
    pub no_viewer: bool,
    #[arg(long,env="YCU_SOUND",default_value_t=true,action=clap::ArgAction::Set,num_args=0..=1,default_missing_value="true",value_parser=clap::builder::BoolishValueParser::new())]
    pub sound: bool,
    #[arg(long)]
    pub no_sound: bool,
    #[arg(long,env="YCU_READ_ONLY",default_value_t=false,action=clap::ArgAction::Set,num_args=0..=1,default_missing_value="true",value_parser=clap::builder::BoolishValueParser::new())]
    pub read_only: bool,
    #[arg(long)]
    pub no_read_only: bool,
    #[arg(long,env="YCU_BACKGROUND_ACTIONS",default_value_t=false,action=clap::ArgAction::Set,num_args=0..=1,default_missing_value="true",value_parser=clap::builder::BoolishValueParser::new())]
    pub background_actions: bool,
    #[arg(long)]
    pub no_background_actions: bool,
}
